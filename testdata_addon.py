"""testdata_addon.py — /testdata: генератор тест-данных для QA (карты, ИНН, СНИЛС, суммы, даты и т.д.)."""
import random
import html

from telegram import Update
from telegram.ext import ContextTypes, CommandHandler


# ─── контрольные суммы ───
def _luhn_checksum(s: str) -> int:
    digits = [int(c) for c in s]
    odd = digits[-1::-2]
    even = digits[-2::-2]
    total = sum(odd)
    for d in even:
        total += sum(divmod(d * 2, 10))
    return total % 10


def _luhn_check_digit(payload: str) -> int:
    return (10 - _luhn_checksum(payload + "0")) % 10


def _gen_card(prefix: str, length: int = 16) -> str:
    payload = prefix + "".join(str(random.randint(0, 9)) for _ in range(length - len(prefix) - 1))
    return payload + str(_luhn_check_digit(payload))


def _fmt_card(num: str) -> str:
    return " ".join(num[i:i + 4] for i in range(0, len(num), 4))


def _gen_inn10() -> str:
    b = [random.randint(0, 9) for _ in range(9)]
    w = [2, 4, 10, 3, 5, 9, 4, 6, 8]
    c = (sum(x * y for x, y in zip(b, w)) % 11) % 10
    return "".join(map(str, b + [c]))


def _gen_inn12() -> str:
    b = [random.randint(0, 9) for _ in range(10)]
    n11 = (sum(x * y for x, y in zip(b, [7, 2, 4, 10, 3, 5, 9, 4, 6, 8])) % 11) % 10
    n12 = (sum(x * y for x, y in zip(b + [n11], [3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8])) % 11) % 10
    return "".join(map(str, b + [n11, n12]))


def _gen_snils() -> str:
    b = [random.randint(0, 9) for _ in range(9)]
    s = sum(x * (9 - i) for i, x in enumerate(b))
    chk = s if s < 100 else (0 if s in (100, 101) else (s % 101 if s % 101 != 100 else 0))
    n = "".join(map(str, b))
    return f"{n[:3]}-{n[3:6]}-{n[6:9]} {chk:02d}"


# ─── генераторы блоков ───
def _block_card() -> str:
    visa = _gen_card("4")
    mc = _gen_card("55")
    mir = _gen_card("2202")
    bad = visa[:-1] + str((int(visa[-1]) + 1) % 10)  # ломаем контрольную цифру
    return (
        "💳 <b>Банковские карты</b>\n\n"
        "<b>Валидные (Luhn ✓):</b>\n"
        f"Visa: <code>{_fmt_card(visa)}</code>\n"
        f"Mastercard: <code>{_fmt_card(mc)}</code>\n"
        f"Мир: <code>{_fmt_card(mir)}</code>\n\n"
        "<b>Невалидные (для негатива):</b>\n"
        f"Битый Luhn: <code>{_fmt_card(bad)}</code>\n"
        f"Короткая: <code>{visa[:15]}</code>\n"
        f"С буквами: <code>{visa[:12]}ABCD</code>\n\n"
        "CVV: <code>123</code> · срок ✓: <code>12/30</code> · просрочен: <code>01/20</code>"
    )


def _block_inn() -> str:
    return (
        "🏢 <b>ИНН</b>\n\n"
        "<b>Валидные:</b>\n"
        f"Юрлицо (10): <code>{_gen_inn10()}</code>\n"
        f"Физлицо (12): <code>{_gen_inn12()}</code>\n\n"
        "<b>Невалидные:</b>\n"
        f"Битая контр. сумма: <code>{_gen_inn10()[:-1] + '0'}</code>\n"
        "Короткий: <code>12345</code> · с буквами: <code>77AB012345</code>"
    )


def _block_snils() -> str:
    return (
        "🪪 <b>СНИЛС</b>\n\n"
        "<b>Валидные:</b>\n"
        f"<code>{_gen_snils()}</code>\n"
        f"<code>{_gen_snils()}</code>\n\n"
        "<b>Невалидные:</b>\n"
        "Битая контр. сумма: <code>112-233-445 00</code>\n"
        "Короткий: <code>112-233 44</code>"
    )


def _block_amount() -> str:
    return (
        "💰 <b>Суммы (граничные / негативные)</b>\n\n"
        "<code>0</code> — ноль\n"
        "<code>0.01</code> — минимальная\n"
        "<code>-0.01</code> — отрицательная\n"
        "<code>999999.99</code> — крупная\n"
        "<code>1000000.00</code> — лимит/превышение\n"
        "<code>0.001</code> — лишний знак после запятой\n"
        "<code>100,00</code> — запятая вместо точки\n"
        "<code>1e6</code> — научная нотация\n"
        "<code>9999999999999.99</code> — переполнение\n"
        "<code>abc</code> — нечисло\n"
        "<code>  100  </code> — пробелы"
    )


def _block_date() -> str:
    return (
        "📅 <b>Даты (граничные / невалидные)</b>\n\n"
        "<code>2024-02-29</code> — високосный ✓\n"
        "<code>2023-02-29</code> — невалидный (не високосный)\n"
        "<code>0001-01-01</code> — минимальная\n"
        "<code>9999-12-31</code> — максимальная\n"
        "<code>2026-13-01</code> — месяц 13\n"
        "<code>2026-00-10</code> — месяц 00\n"
        "<code>31.13.2026</code> — невалидный формат\n"
        "<code>2026-02-30</code> — 30 февраля\n"
        "Срок карты ✓: <code>12/30</code> · просрочен: <code>01/20</code>"
    )


def _block_phone() -> str:
    n = "".join(str(random.randint(0, 9)) for _ in range(10))
    return (
        "📞 <b>Телефоны</b>\n\n"
        "<b>Валидные:</b>\n"
        f"<code>+79{n[:9]}</code>\n"
        f"<code>8 (9{n[1:3]}) {n[3:6]}-{n[6:8]}-{n[8:10]}</code>\n\n"
        "<b>Невалидные:</b>\n"
        "Короткий: <code>+7916</code> · без кода: <code>1234567</code>\n"
        "С буквами: <code>+7916ABC4567</code> · лишние цифры: <code>+791612345678901</code>"
    )


def _block_email() -> str:
    return (
        "📧 <b>Email</b>\n\n"
        "<b>Валидные:</b>\n"
        "<code>test@example.com</code>\n"
        "<code>user.name+tag@sub.domain.ru</code>\n\n"
        "<b>Невалидные:</b>\n"
        "<code>test@</code> · <code>@example.com</code> · <code>test example.com</code>\n"
        "<code>test@@example.com</code> · <code>test@.com</code> · <code>тест@почта.рф</code> (юникод)"
    )


_CATS = {
    "карт": _block_card, "card": _block_card,
    "инн": _block_inn, "inn": _block_inn,
    "снилс": _block_snils, "snils": _block_snils,
    "сумм": _block_amount, "amount": _block_amount, "деньг": _block_amount, "оплат": _block_amount,
    "дат": _block_date, "date": _block_date,
    "телефон": _block_phone, "phone": _block_phone, "тел": _block_phone, "номер": _block_phone,
    "email": _block_email, "почт": _block_email, "мейл": _block_email, "mail": _block_email, "@": _block_email,
}


async def cmd_testdata(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    arg = " ".join(context.args).lower() if context.args else ""
    block = None
    for key, fn in _CATS.items():
        if key in arg:
            block = fn
            break
    if block is None:
        await update.message.reply_text(
            "🧪 <b>Генератор тест-данных</b>\n\n"
            "Категории:\n"
            "• <code>/testdata карта</code> — банковские карты (Luhn)\n"
            "• <code>/testdata инн</code> — ИНН 10/12\n"
            "• <code>/testdata снилс</code> — СНИЛС\n"
            "• <code>/testdata сумма</code> — граничные суммы\n"
            "• <code>/testdata дата</code> — граничные даты\n"
            "• <code>/testdata телефон</code> — телефоны\n"
            "• <code>/testdata email</code> — email\n\n"
            "Каждая — валидные + невалидные значения для негативных тестов.",
            parse_mode="HTML",
        )
        return
    await update.message.reply_text(block(), parse_mode="HTML")


def register(app):
    app.add_handler(CommandHandler("testdata", cmd_testdata))
