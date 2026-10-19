#НП: Проверяем распознавание запросов на голосовое напоминание.
import ast
import re
from pathlib import Path


def reminder_pattern():
    source = Path(__file__).with_name(
        "voice_suggest.py"
    ).read_text(encoding="utf-8")

    tree = ast.parse(source)

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if any(
                isinstance(target, ast.Name)
                and target.id == "reminder_request"
                for target in node.targets
            ):
                return ast.literal_eval(node.value.args[0])

    raise AssertionError("Не найден шаблон напоминания")


def test_reminder_phrases():
    pattern = reminder_pattern()

    for phrase in (
        "Напомни в субботу сделать тест",
        "напомни мне завтра позвонить",
        "Поставь напоминание через час",
        "Создай напоминание на пятницу",
    ):
        assert re.match(pattern, phrase, re.IGNORECASE), phrase


def test_unrelated_commands():
    pattern = reminder_pattern()

    for phrase in (
        "Добавь заметку",
        "Какая погода",
        "Найди информацию",
        "Напоминание о встрече",
    ):
        assert not re.match(pattern, phrase, re.IGNORECASE), phrase
