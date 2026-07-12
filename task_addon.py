"""/task — умный роутер: есть время → напоминание (день без часа → 9:00), нет → задача."""
import logging
import re
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from config import is_allowed
from utils import (
    RE_TOMORROW, RE_TODAY, RE_DAY_AFTER_TOMORROW_RU, RE_DAY_AFTER_TOMORROW_EN,
    RE_WEEKDAY_RU, RE_WEEKDAY_EN, RE_IN_RU, RE_IN_ENG, RE_AT_RU, RE_AT_EN,
)

log = logging.getLogger(__name__)

_DEFAULT_HOUR = "9"
# час указан явно: HH:MM, или "в HH", или маркер "утром/днём/вечером/ночью"
_RE_HHMM = re.compile(r"\b\d{1,2}:\d{2}\b")
_RE_DAYPART = re.compile(r"(?i)\b(утром|днём|днем|вечером|ночью)\b")


def _first_is_day_marker(args):
    """True, если первый(е) токен(ы) — маркер ДНЯ (завтра/сегодня/послезавтра/будни-день)."""
    if not args:
        return False
    a0 = args[0]
    if RE_TOMORROW.match(a0) or RE_TODAY.match(a0):
        return True
    if RE_DAY_AFTER_TOMORROW_RU.match(a0) or RE_DAY_AFTER_TOMORROW_EN.match(a0):
        return True
    if RE_WEEKDAY_RU.match(a0) or RE_WEEKDAY_EN.match(a0):
        return True
    # "в понедельник" — предлог + день недели
    if (RE_AT_RU.match(a0) or RE_AT_EN.match(a0)) and len(args) >= 2 and (
            RE_WEEKDAY_RU.match(args[1]) or RE_WEEKDAY_EN.match(args[1])):
        return True
    return False


def has_time_marker(args):
    """True, если в аргументах есть ЛЮБОЙ временной маркер (день / через N / HH:MM / в HH)."""
    if not args:
        return False
    if _first_is_day_marker(args):
        return True
    a0 = args[0]
    if RE_IN_RU.match(a0) or RE_IN_ENG.match(a0):  # через / in
        return True
    joined = " ".join(args)
    if _RE_HHMM.search(joined):
        return True
    # "в HH" (RE_AT ожидает отдельный токен-час после "в")
    for i, tok in enumerate(args[:-1]):
        if (RE_AT_RU.match(tok) or RE_AT_EN.match(tok)) and args[i + 1].isdigit():
            return True
    return False


def _has_explicit_hour(args):
    """True, если час указан явно (HH:MM / в HH / утром-вечером)."""
    joined = " ".join(args)
    if _RE_HHMM.search(joined) or _RE_DAYPART.search(joined):
        return True
    for i, tok in enumerate(args[:-1]):
        if (RE_AT_RU.match(tok) or RE_AT_EN.match(tok)) and args[i + 1].isdigit():
            return True
    return False


def _inject_default_hour(args):
    """День указан, час нет → вставить 'в 9' после дневного маркера.
    Маркер = 1 токен (завтра/сегодня/послезавтра/weekday), кроме 'в <weekday>' = 2 токена."""
    if not args:
        return args
    a0 = args[0]
    # "в понедельник" — предлог + день недели → маркер занимает 2 токена
    if (RE_AT_RU.match(a0) or RE_AT_EN.match(a0)) and len(args) >= 2 and (
            RE_WEEKDAY_RU.match(args[1]) or RE_WEEKDAY_EN.match(args[1])):
        n = 2
    else:
        n = 1
    return list(args[:n]) + ["\u0432", _DEFAULT_HOUR] + list(args[n:])


def _strip_task_markers(args):
    """Убирает из args маркеры задач (#список в конце, ведущие !/? приоритета),
    т.к. в напоминаниях они не имеют смысла и иначе попадут в текст мусором."""
    if not args:
        return args
    out = list(args)
    # #список — последний токен, начинающийся с # (или #список приклеен к слову в конце)
    # ищем токен, начинающийся с '#', и отбрасываем его и всё после
    for i, tok in enumerate(out):
        if tok.startswith("#"):
            out = out[:i]
            break
    # ведущий !/? приоритета: после инъекции часа приоритетный токен может быть
    # не первым (идёт после "завтра в 9"). Чистим префикс !/? у первого токена,
    # который начинается с ! или ? и содержит буквы (т.е. это "!срочно", а не пунктуация).
    for i, tok in enumerate(out):
        if len(tok) > 1 and tok[0] in "!?" and tok[1:].strip():
            out[i] = tok[1:]
            break
        if tok in ("!", "?"):
            # одиночный маркер-токен — убираем, если есть что дальше
            if i + 1 < len(out):
                out = out[:i] + out[i + 1:]
            break
    return out


async def cmd_task(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if not is_allowed(uid, context.bot_data):
        return
    args = context.args or []
    if not args:
        await update.message.reply_text(
            "\u0418\u0441\u043f\u043e\u043b\u044c\u0437\u043e\u0432\u0430\u043d\u0438\u0435:\n"
            "/task \u0437\u0430\u0432\u0442\u0440\u0430 \u043a\u0443\u043f\u0438\u0442\u044c \u0445\u043b\u0435\u0431 \u2014 \u043d\u0430\u043f\u043e\u043c\u0438\u043d\u0430\u043d\u0438\u0435 (\u0434\u0435\u043d\u044c \u0431\u0435\u0437 \u0447\u0430\u0441\u0430 \u2192 9:00)\n"
            "/task \u043a\u0443\u043f\u0438\u0442\u044c \u0445\u043b\u0435\u0431 \u2014 \u0437\u0430\u0434\u0430\u0447\u0430 \u0432 \u0441\u043f\u0438\u0441\u043e\u043a"
        )
        return

    if has_time_marker(args):
        # день указан, час нет → форсим 9:00
        new_args = args
        if _first_is_day_marker(args) and not _has_explicit_hour(args):
            new_args = _inject_default_hour(args)
        new_args = _strip_task_markers(new_args)
        context.args = new_args
        from rem_handlers import cmd_rem
        await cmd_rem(update, context)
    else:
        context.args = args
        from todo_addon import cmd_todo_add
        await cmd_todo_add(update, context)


def register(app: Application):
    app.add_handler(CommandHandler("task", cmd_task))
    log.info("task_addon | registered: /task")
