"""Ядро /doctor — чекеры целостности данных. Чистые функции на структурах,
без БД/PTB (тестируемо на фикстурах). Каждый чекер: data -> list[Issue]."""
from __future__ import annotations
from dataclasses import dataclass
import json
import re

_OWNER_ID = 507121583
_VALID_KINDS = {"once", "every", "weekly", "weekdays", "monthly",
                "yearly", "multi_weekly", "cron"}
# повторяющиеся: для них next_run в прошлом — норма (поллер пересчитает).
# залипание проверяем только для once.
_ONE_SHOT_KINDS = {"once"}


@dataclass
class Issue:
    severity: str  # "crit" | "warn"
    code: str
    detail: str


# ── reminders (список dict-строк из БД) ──

def _valid_stored_attachment(meta) -> bool:
    """Recognize stored attachment metadata, not on-disk file availability."""
    if not isinstance(meta, dict):
        return False
    item_id, name = meta.get("id"), meta.get("name")
    return (isinstance(item_id, str) and re.fullmatch(r"[0-9a-f]{12}", item_id) is not None
            and isinstance(name, str) and 0 < len(name) <= 255
            and name not in (".", "..") and "/" not in name and "\\" not in name
            and not any(ord(c) < 32 for c in name))


def _has_reminder_attachment(row: dict) -> bool:
    """Recognize deliverable attachment *metadata* without filesystem access.

    Telegram file IDs and MiniApp's JSON metadata are separate supported
    delivery paths. This pure checker validates the same metadata shape as
    reminder_media.stored_files; physical file availability is checked there
    at delivery time.
    """
    file_id = row.get("attachment_file_id")
    if (isinstance(file_id, str) and file_id.strip()
            and row.get("attachment_type") in {"photo", "document", "video"}):
        return True

    raw = row.get("attachments")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return False
    if not isinstance(raw, list):
        return False

    return any(_valid_stored_attachment(meta) for meta in raw[:10])


def check_reminders(rows: list[dict], now_ts: int) -> list[Issue]:
    out = []
    for r in rows:
        rid = r.get("id")
        kind = r.get("kind")
        enabled = r.get("enabled")
        # неизвестный kind
        if kind not in _VALID_KINDS:
            out.append(Issue("crit", "unknown_kind", f"#{rid}: kind={kind!r}"))
        # залипшее once: active + время в прошлом (>5 мин, чтобы не ловить гонку поллера)
        if enabled == 1 and kind in _ONE_SHOT_KINDS:
            nr = r.get("next_run_utc_ts")
            if isinstance(nr, int) and nr < now_ts - 300:
                age_h = (now_ts - nr) // 3600
                out.append(Issue("warn", "stuck_once",
                                 f"#{rid}: active, next_run {age_h}ч в прошлом"))
        # cron без выражения
        if kind == "cron" and not (r.get("cron_expr") or "").strip():
            out.append(Issue("crit", "cron_no_expr", f"#{rid}: kind=cron без cron_expr"))
        # изоляция VK: vk_peer_id только у owner
        if r.get("vk_peer_id") is not None and r.get("user_id") != _OWNER_ID:
            out.append(Issue("crit", "vk_peer_leak",
                             f"#{rid}: vk_peer_id у не-owner user_id={r.get('user_id')}"))
        # Идентификаторы обязательны всегда; текст может отсутствовать при
        # напоминании только с Telegram/MiniApp-вложением.
        for fld in ("chat_id", "user_id"):
            if r.get(fld) in (None, ""):
                out.append(Issue("crit", "null_field", f"#{rid}: пустое {fld}"))
        text = r.get("text")
        if not isinstance(text, str) or not text.strip():
            if not _has_reminder_attachment(r):
                out.append(Issue("crit", "null_field", f"#{rid}: пустое text"))
    return out


# ── notes (list dict) ──

def _has_note_attachment(note: dict) -> bool:
    # Telegram stores a reusable photo file ID; MiniApp stores a list of
    # attachment metadata. Both are legitimate content without a caption.
    photo = note.get("photo_file_id")
    if isinstance(photo, str) and photo.strip():
        return True
    attachments = note.get("attachments")
    return isinstance(attachments, list) and any(
        _valid_stored_attachment(meta) for meta in attachments)


def check_notes(notes: list[dict], normalize_tag, dedupe_tags) -> list[Issue]:
    out = []
    seen_ids = {}
    for n in notes:
        nid = n.get("id")
        if nid in seen_ids:
            out.append(Issue("warn", "dup_note_id", f"note id={nid} дублируется"))
        seen_ids[nid] = True
        if nid is None:
            out.append(Issue("crit", "note_no_id", "note: нет id"))
        text = n.get("text")
        if (not isinstance(text, str) or not text.strip()) and not _has_note_attachment(n):
            out.append(Issue("crit", "note_no_text", f"note id={nid}: нет текста или вложений"))
        if n.get("user_id") in (None, ""):
            out.append(Issue("crit", "note_no_user", f"note id={nid}: нет user_id"))
        tags = n.get("tags") or []
        # неканоничные теги
        for t in tags:
            if t != normalize_tag(t):
                out.append(Issue("warn", "noncanon_tag",
                                 f"note id={nid}: тег {t!r} → {normalize_tag(t)!r}"))
        # дубли тегов после нормализации
        if len(tags) != len(dedupe_tags(tags)):
            out.append(Issue("warn", "dup_tag", f"note id={nid}: дубли тегов {tags}"))
    return out


# ── birthdays (list dict) — инвариант изоляции ──

def check_birthdays(bdays: list[dict]) -> list[Issue]:
    out = []
    for i, b in enumerate(bdays):
        who = b.get("name") or f"#{i}"
        if b.get("user_id") in (None, ""):
            out.append(Issue("crit", "bday_no_user",
                             f"{who}: нет user_id (риск кросс-доставки)"))
        d, m = b.get("day"), b.get("month")
        if not (isinstance(d, int) and isinstance(m, int)
                and 1 <= m <= 12 and 1 <= d <= 31):
            out.append(Issue("crit", "bday_bad_date", f"{who}: день/месяц {d}/{m}"))
        elif (m in (4, 6, 9, 11) and d > 30) or (m == 2 and d > 29):
            out.append(Issue("warn", "bday_impossible_date",
                             f"{who}: {d:02d}.{m:02d} не существует"))
    return out


# ── todos (вложенный dict {user_id: {list: [tasks]}}) ──

def check_todos(todos: dict) -> list[Issue]:
    out = []
    if not isinstance(todos, dict):
        return [Issue("crit", "todos_shape", f"todos.json не dict, а {type(todos).__name__}")]
    for uid, lists in todos.items():
        if not isinstance(lists, dict):
            out.append(Issue("crit", "todos_shape",
                             f"user {uid}: значение не dict ({type(lists).__name__})"))
            continue
        for lname, items in lists.items():
            if not isinstance(items, list):
                out.append(Issue("crit", "todos_list_shape",
                                 f"user {uid}/{lname}: не список"))
    return out


# ── сборка отчёта ──

def format_report(sections: dict) -> str:
    """sections: {'Напоминания': [Issue,...], ...}. → текст с 🔴/🟡/✅."""
    lines = ["🩺 DOCTOR — проверка целостности данных", ""]
    total_crit = total_warn = 0
    for title, issues in sections.items():
        crit = [i for i in issues if i.severity == "crit"]
        warn = [i for i in issues if i.severity == "warn"]
        total_crit += len(crit)
        total_warn += len(warn)
        if not issues:
            lines.append(f"✅ {title}: чисто")
            continue
        lines.append(f"{'🔴' if crit else '🟡'} {title}: {len(crit)} крит, {len(warn)} предупр")
        for i in (crit + warn)[:8]:  # первые 8 на секцию
            mark = "🔴" if i.severity == "crit" else "🟡"
            lines.append(f"   {mark} [{i.code}] {i.detail}")
        if len(issues) > 8:
            lines.append(f"   … ещё {len(issues) - 8}")
    lines += ["", f"Итого: {total_crit} критических, {total_warn} предупреждений"]
    if total_crit == 0 and total_warn == 0:
        lines.append("✅ Все проверки пройдены.")
    return "\n".join(lines)


# ── FTS осиротевшие (чистая: два множества id) ──

def check_fts_orphans(db_ids: set, fts_ref_ids: set) -> list:
    orphans = fts_ref_ids - db_ids
    if not orphans:
        return []
    sample = sorted(orphans)[:10]
    return [Issue("warn", "fts_orphan",
                  f"{len(orphans)} FTS-записей без напоминания (ref_id: {sample})")]


def check_geocode_cache(cache_kinds, ttl_kinds):
    uncovered = set(cache_kinds) - set(ttl_kinds)
    if not uncovered:
        return []
    return [Issue("warn", "geocode_uncovered_kind", f"kind: {sorted(uncovered)}")]
