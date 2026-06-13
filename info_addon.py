"""
info_addon.py — погода и курс валют.

Команды:
  /weather [город]  — погода (по умолчанию Москва)
  /rate [валюта]    — курс валюты
  /rates            — все основные курсы
"""
from __future__ import annotations

import json
import logging
from config import is_allowed
import urllib.request
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Optional

from telegram import Update
from utils import safe_edit
from telegram.ext import Application, CommandHandler, ContextTypes

log = logging.getLogger("info_addon")

_ALLOWED_PATH = Path("/root/telegram_bot/Data/gpt_allowed_user_id.txt")
_DEFAULT_CITY = "Москва"

CURRENCY_NAMES = {
    "USD": "Доллар США",    "EUR": "Евро",
    "GBP": "Фунт",          "CNY": "Юань",
    "JPY": "Иена",          "CHF": "Франк швейцарский",
    "TRY": "Лира турецкая", "KZT": "Тенге",
    "BYN": "Рубль белорусский", "UAH": "Гривна",
}

CITY_TRANSLATE = {
    "москва": "Moscow", "спб": "Saint Petersburg",
    "санкт-петербург": "Saint Petersburg", "питер": "Saint Petersburg",
    "новосибирск": "Novosibirsk", "екатеринбург": "Yekaterinburg",
    "казань": "Kazan", "краснодар": "Krasnodar", "сочи": "Sochi",
    "ростов": "Rostov-on-Don", "уфа": "Ufa", "пермь": "Perm",
}


def _allowed(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    allowed = context.bot_data.get("gpt_allowed_user_id")
    if allowed is None:
        try:
            allowed = int(_ALLOWED_PATH.read_text(encoding="utf-8").strip())
            context.bot_data["gpt_allowed_user_id"] = allowed
        except Exception:
            return True
    return int(user_id) == int(allowed)


_WEATHER_RU = {
    "clear": "Ясно", "sunny": "Солнечно",
    "partly cloudy": "Переменная облачность", "cloudy": "Облачно",
    "overcast": "Пасмурно", "mist": "Туман", "fog": "Туман",
    "light rain": "Небольшой дождь", "moderate rain": "Умеренный дождь",
    "heavy rain": "Сильный дождь", "light drizzle": "Морось",
    "patchy rain possible": "Возможен дождь", "patchy rain nearby": "Местами дождь",
    "light snow": "Небольшой снег", "moderate snow": "Умеренный снег",
    "heavy snow": "Сильный снег", "snow": "Снег",
    "light snow shower": "Небольшой снег", "snow shower": "Снегопад",
    "blizzard": "Метель", "blowing snow": "Позёмка",
    "thunderstorm": "Гроза", "light rain shower": "Небольшой ливень",
    "rain shower": "Ливень", "patchy light snow": "Местами лёгкий снег",
    "patchy light rain": "Местами лёгкий дождь",
    "moderate or heavy snow showers": "Сильный снегопад",
    "light freezing rain": "Лёгкий ледяной дождь", "freezing rain": "Ледяной дождь",
    "sleet": "Мокрый снег", "ice pellets": "Град",
    "patchy snow possible": "Возможен снег",
    "patchy light rain with thunder": "Местами дождь с грозой",
    "thundery outbreaks in nearby": "Местами гроза",
    "thundery outbreaks possible": "Возможна гроза",
    "blowing snow": "Позёмка",
    "moderate or heavy rain shower": "Сильный ливень",
    "moderate or heavy freezing rain": "Сильный ледяной дождь",
    "moderate or heavy rain with thunder": "Сильный дождь с грозой",
    "patchy light snow with thunder": "Местами снег с грозой",
    "smog": "Смог", "haze": "Дымка", "mist or fog": "Туман",
    "freezing fog": "Ледяной туман", "dust": "Пыльная мгла",
}

_WEATHER_FALLBACK = [
    ("smog", "Смог"), ("haze", "Дымка"),
    ("freezing fog", "Ледяной туман"), ("fog", "Туман"), ("mist", "Туман"),
    ("thunder", "Гроза"), ("blizzard", "Метель"),
]

def _translate_weather(desc: str) -> str:
    d = (desc or "").lower().strip()
    if d in _WEATHER_RU:
        return _WEATHER_RU[d]
    for _kw, _ru in _WEATHER_FALLBACK:
        if _kw in d:
            return _ru
    return desc

_MORPH = None

def _to_nominative(city: str) -> str:
    """Русский город -> именительный падеж (Ногинске -> ногинск). Латиницу не трогаем."""
    global _MORPH
    try:
        import re as _re
        if not _re.search(r"[а-яёА-ЯЁ]", city):
            return city
        if _MORPH is None:
            import pymorphy3
            _MORPH = pymorphy3.MorphAnalyzer()
        out = []
        for tok in city.split():
            if _re.search(r"[а-яёА-ЯЁ]", tok):
                pp = _MORPH.parse(tok)
                inf = pp[0].inflect({"nomn"}) if pp else None
                out.append(inf.word if inf else tok)
            else:
                out.append(tok)
        return " ".join(out)
    except Exception:
        return city


def _get_weather(city: str) -> Optional[str]:
    try:
        city = _to_nominative(city)
        city_en  = CITY_TRANSLATE.get(city.lower(), city)
        city_enc = urllib.parse.quote(city_en)
        url = f"https://wttr.in/{city_enc}?format=j1"
        headers = {"User-Agent": "curl/7.68.0"}
        # wttr.in блокирует RU IP — идём через SOCKS5 proxy
        try:
            from proxy_config import PROXY_URL
        except Exception:
            PROXY_URL = None
        data = None
        last_err = None
        import httpx
        for attempt in range(3):
            try:
                with httpx.Client(proxy=PROXY_URL, timeout=10.0) as cli:
                    resp = cli.get(url, headers=headers)
                    resp.raise_for_status()
                    data = resp.json()
                break
            except Exception as e:
                last_err = e
                log.warning("wttr attempt %d/3 failed: %r", attempt + 1, e)
                if attempt < 2:
                    import time as _time
                    _time.sleep(2)
        if data is None:
            raise last_err if last_err else RuntimeError("wttr: no data")

        cur      = data["current_condition"][0]
        area     = data["nearest_area"][0]
        city_name = area["areaName"][0]["value"]
        country   = area["country"][0]["value"]
        _COUNTRY_RU = {"Russia": "Россия", "United States of America": "США",
            "United Kingdom": "Великобритания", "Germany": "Германия",
            "France": "Франция", "Italy": "Италия", "Spain": "Испания",
            "Japan": "Япония", "China": "Китай", "Turkey": "Турция",
            "Belarus": "Беларусь", "Ukraine": "Украина", "Kazakhstan": "Казахстан",
            "Georgia": "Грузия", "Armenia": "Армения", "Azerbaijan": "Азербайджан"}
        country = _COUNTRY_RU.get(country, country)
        temp_c    = cur["temp_C"]
        feels     = cur["FeelsLikeC"]
        desc      = _translate_weather(cur["weatherDesc"][0]["value"])
        humidity  = cur["humidity"]
        wind_kmph = cur["windspeedKmph"]

        forecast_lines = []
        days = ["Сегодня", "Завтра", "Послезавтра"]
        for i, day in enumerate(data["weather"][:3]):
            max_t = day["maxtempC"]
            min_t = day["mintempC"]
            d     = _translate_weather(day["hourly"][4]["weatherDesc"][0]["value"]) if day.get("hourly") else ""
            forecast_lines.append(f"  {days[i]}: {min_t}…{max_t}°C, {d}")

        return "\n".join([
            f"🌤 Погода: {city_name}, {country}",
            f"🌡 {temp_c}°C (ощущается {feels}°C)",
            f"☁️ {desc}",
            f"💧 Влажность: {humidity}%",
            f"💨 Ветер: {wind_kmph} км/ч",
            "", "📅 Прогноз:", *forecast_lines,
        ])
    except Exception as e:
        log.exception("weather error: %r", e)
        return None


def _get_rates() -> Optional[dict]:
    try:
        url = "https://api.exchangerate-api.com/v4/latest/RUB"
        req = urllib.request.Request(url, headers={"User-Agent": "curl/7.68.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        raw = data.get("rates", {})
        return {code: (1.0 / rate) for code, rate in raw.items() if rate > 0}
    except Exception as e:
        log.exception("rates error: %r", e)
        return None


def _fmt_rate(code: str, rates: dict) -> Optional[str]:
    code  = code.upper()
    value = rates.get(code)
    if not value:
        return None
    name = CURRENCY_NAMES.get(code, code)
    return f"1 {code} = {value:.2f} ₽  ({name})"


async def cmd_weather(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    city = " ".join(context.args or []).strip() or _DEFAULT_CITY
    msg  = await update.message.reply_text(f"🌤 Получаю погоду для {city}...")
    import asyncio
    result = await asyncio.get_event_loop().run_in_executor(None, _get_weather, city)
    if result:
        await safe_edit(msg, result)
    else:
        await safe_edit(msg, f"❌ Не удалось получить погоду для «{city}».\nПопробуй: /weather Moscow")


async def cmd_rate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    code = (context.args[0] if context.args else "USD").upper()
    msg  = await update.message.reply_text("💱 Получаю курс...")
    import asyncio
    rates = await asyncio.get_event_loop().run_in_executor(None, _get_rates)
    if not rates:
        await safe_edit(msg, "❌ Не удалось получить курсы валют.")
        return
    result = _fmt_rate(code, rates)
    if result:
        await safe_edit(msg, f"💱 Курс на {datetime.now().strftime('%d.%m.%Y')}:\n{result}")
    else:
        await safe_edit(msg, f"❌ Валюта «{code}» не найдена.\nПопробуй: USD EUR GBP CNY TRY")


async def cmd_rates(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update.effective_user.id, context.bot_data):
        return
    msg = await update.message.reply_text("💱 Получаю курсы...")
    import asyncio
    rates = await asyncio.get_event_loop().run_in_executor(None, _get_rates)
    if not rates:
        await safe_edit(msg, "❌ Не удалось получить курсы валют.")
        return
    lines = [f"💱 Курсы на {datetime.now().strftime('%d.%m.%Y')}:", ""]
    for code in ["USD", "EUR", "GBP", "CNY", "TRY", "CHF", "KZT"]:
        r = _fmt_rate(code, rates)
        if r:
            lines.append(r)
    await safe_edit(msg, "\n".join(lines))



async def cmd_exchange(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/exchange 100 USD RUB — конвертер валют."""
    if not is_allowed(update.effective_user.id, context.bot_data):
        return

    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text(
            "Использование:\n"
            "/exchange 100 USD — перевести в рубли\n"
            "/exchange 100 USD EUR — перевести в евро\n"
            "/exchange 5000 RUB USD — рубли в доллары"
        )
        return

    # Парсим аргументы
    import re
    text = " ".join(args).upper()

    # Ищем число и валюты
    m = re.match(r"([\d.,]+)\s+([A-Z]{3})(?:\s+([A-Z]{3}))?", text)
    if not m:
        await update.message.reply_text(
            "Не удалось распознать.\n"
            "Пример: /exchange 100 USD или /exchange 100 USD EUR"
        )
        return

    amount   = float(m.group(1).replace(",", "."))
    from_cur = m.group(2)
    to_cur   = m.group(3) or "RUB"

    msg = await update.message.reply_text("💱 Считаю...")

    import asyncio
    rates = await asyncio.get_event_loop().run_in_executor(None, _get_rates)

    if not rates:
        await safe_edit(msg, "❌ Не удалось получить курсы валют.")
        return

    # Конвертируем через RUB как базовую валюту
    # rates содержит цену в RUB за 1 единицу валюты
    if from_cur == "RUB":
        amount_in_rub = amount
    elif from_cur in rates:
        amount_in_rub = amount * rates[from_cur]
    else:
        await safe_edit(msg, f"❌ Валюта «{from_cur}» не найдена.")
        return

    if to_cur == "RUB":
        result = amount_in_rub
    elif to_cur in rates:
        result = amount_in_rub / rates[to_cur]
    else:
        await safe_edit(msg, f"❌ Валюта «{to_cur}» не найдена.")
        return

    from_name = CURRENCY_NAMES.get(from_cur, from_cur)
    to_name   = CURRENCY_NAMES.get(to_cur, "Рубль" if to_cur == "RUB" else to_cur)

    # Форматируем результат
    if result >= 1:
        result_str = f"{result:,.2f}".replace(",", " ")
    else:
        result_str = f"{result:.4f}"

    amount_str = f"{amount:,.2f}".replace(",", " ")

    await safe_edit(msg, 
        f"💱 {amount_str} {from_cur} = {result_str} {to_cur}\n"
        f"({from_name} → {to_name})"
    )

def setup(app: Application) -> None:
    app.add_handler(CommandHandler("weather", cmd_weather))
    app.add_handler(CommandHandler("rate",    cmd_rate))
    app.add_handler(CommandHandler("rates",    cmd_rates))
    app.add_handler(CommandHandler("exchange", cmd_exchange))
    log.info("info_addon | registered: /weather /rate /rates")
