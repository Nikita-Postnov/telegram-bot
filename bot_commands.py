"""
bot_commands.py — обработчики команд: help, ping, meet, start/stop, tz, export, clone, info.
"""
from __future__ import annotations
import asyncio
import json as _json
import logging
import os
import re
from datetime import datetime, timedelta, time
from pathlib import Path as _Path
from typing import Any, Optional
from zoneinfo import ZoneInfo
from croniter import croniter

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import Application, ContextTypes

from config import (
    DB_PATH, BASE_DIR, TZ, UTC, BOT_START_TIME, DEFAULT_TZ_KEY,
    ENABLED_ACTIVE, ENABLED_PAUSED, ENABLED_DISABLED,
    KIND_ONCE, KIND_EVERY, KIND_WEEKDAYS, KIND_WEEKLY,
    KIND_MONTHLY, KIND_YEARLY, KIND_MULTI_WEEKLY,
    now_utc_ts, _user_tz, _extract_context,
    wake_poller,    KIND_CRON,
)
from utils import (
    RU_MONTHS_GEN, _format_interval, utc_ts_to_local_str,
    interval_seconds, parse_hhmm,
    next_weekday_at, next_monthly_at, next_yearly_at,
    next_multi_weekday_at, next_weekday_occurrence,
    encode_weekly_spec, decode_weekly_spec,
    encode_monthly_spec, decode_monthly_spec,
    encode_yearly_spec, decode_yearly_spec,
    encode_multi_weekly_spec, decode_multi_weekly_spec,
    escape_md, preview_btn, format_duration_hm,
)
from db import Db, ReminderRow
from bot_helpers import (
    resolve_rid,
    send_to_context, try_delete_user_command, thread_id_from_update,
    _message_text_or_caption, _timer_key,
)
from bot_render import (
    RU_WD_NAMES, render_kind, render_rows_with_numbers,
    reminder_actions_kb, build_rows_kb_numbered,
)


# ─────────────────────────────────────────────
#  Command handlers
# ─────────────────────────────────────────────


async def _save_user_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Сохраняем chat_id пользователя для inline-режима."""
    if update.effective_user and update.effective_chat:
        context.bot_data[f"user_chat_{update.effective_user.id}"] = update.effective_chat.id


async def cmd_start_inline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработка /start inline_XXX — создаём напоминание или заметку."""
    args = context.args or []
    if not args or not args[0].startswith("inline_"):
        await update.message.reply_text("Привет! Используй /help чтобы узнать все команды.")
        return

    import base64
    param = args[0][7:]  # убираем "inline_"
    # Добавляем паддинг
    padding = 4 - len(param) % 4
    if padding != 4:
        param += "=" * padding
    try:
        text = base64.urlsafe_b64decode(param).decode()
    except Exception:
        await update.message.reply_text("❌ Не удалось прочитать параметр.")
        return

    if text.startswith("!"):
        # Создаём заметку
        context.args = text[1:].strip().split()
        from notes_addon import cmd_note
        await cmd_note(update, context)
    else:
        # Создаём напоминание
        context.args = text.split()
        from bot import cmd_rem
        await cmd_rem(update, context)

async def cmd_app(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("📝 Открыть", url="https://t.me/npostnov_notesbot/notes")
    ]])
    await update.message.reply_text("📝 Заметки и задачи:", reply_markup=keyboard)


async def cmd_dash(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("📊 Дашборд: https://ultravds-bot.tail06d969.ts.net/dash/")


def _build_help_pages() -> list:
    part1 = "\n".join([
        "📖 СПРАВКА ПО КОМАНДАМ",
        "",
        "🔒 У каждого свои данные — чужое не видно. Общее — только «Общие списки».",
        "",
        "/what — обзор возможностей",
        "/stats — данные и аптайм",
        "/id — мой Telegram ID",
        "",
        "━━━ 🔐 Генератор паролей ━━━",
        "",
        "/genpass (или /passgen) — надёжный пароль (16 символов).",
        "  По умолчанию: буквы + цифры, БЕЗ похожих (0/O/1/l/I)",
        "  и БЕЗ спецсимволов — удобно набирать вручную.",
        "/genpass 24 — задать длину (от 4 до 64).",
        "/genpass spec — добавить спецсимволы (!@#$%^&*-_=+?).",
        "/genpass x3 — сразу несколько вариантов (до 10).",
        "/genpass pin — PIN из цифр (по умолчанию 4).",
        "/genpass pin 6 — PIN заданной длины.",
        "Комбинации: /genpass 20 x3, /genpass 24 spec, /genpass pin 6 x3",
        "",
        "Пароль приходит в моноблоке — тап копирует его.",
        "Кнопка «🗑 Удалить» убирает сообщение из чата.",
        "Безопасность: генерируется через secrets (криптостойко),",
        "НИЧЕГО не хранится и не пишется в логи — сгенерировал и забыл.",
        "",
        "━━━ 💳 Подписки ━━━",
        "",
        "/sub яндекс плюс 399 каждый месяц 15-го — новый платёж (напомнит за 2 дня и в день списания)",
        "  /sub icloud 149 в год 12.03 · /sub vps 5$ ежемесячно 3 числа за 3 дня",
        "  /sub icloud 1490 в год оплачено до 12.03.2028 — уже оплачено наперёд",
        "/subs — список: ближайшее списание, оплачено, пауза, отменил",
        "",
        "━━━ 👥 Общие списки ━━━",
        "",
        "/share продукты — общий список покупок и кого позвать (/share ремонт дела — дела)",
        "/lists — общие списки и приглашения, тап по пункту — отметить",
        "/sadd продукты: молоко, хлеб — добавить пункты (или /sadd 1 молоко)",
        "",
        "━━━ 👁 Слежение ━━━",
        "",
        "/watch https://магазин/товар — пришлёт, когда поменяется цена или текст",
        "  /watch https://… ниже 5000 каждый час — только дешевле порога, проверка раз в час",
        "  /watch https://… css:.price — следить за одним элементом",
        "/watches — сторожа: проверить, пауза, удалить",
        "",
        "━━━ 🧠 Спроси свои записи ━━━",
        "",
        "/recall что я писал про AdGuard? — ответ по моим записям со ссылками на источники",
        "",
        "━━━ 🔔 Напоминания ━━━",
        "",
        "/rem — основная команда:",
        "  /rem завтра 09:00 позвонить Ивану",
        "  /rem через 30 минут поставить чайник",
        "  /rem через 2 часа проверить почту",
        "  /rem через 3 дня позвонить  — сработает через 3 дня в это же время",
        "  /rem через N дней ТЕКСТ  — сохраняет текущее время суток",
        "  /rem послезавтра 14:00 встреча",
        "  /rem понедельник 09:00 стендап",
        "",
        "Повторяющиеся:",
        "  /rem каждый день 20:00 вечерний обзор",
        "  /rem каждые пн,ср,пт 09:00 стендап",
        "  /rem каждый 15 числа 10:00 зарплата",
        "  /rem_every 2 часа проверить логи",
        "  /rem_weekdays 09:00 стендап",
        "",
        "/rem_cron — cron-выражение (5 полей: мин час день месяц день_недели):",
        "  /rem_cron 0 9 * * 1-5 утренний стендап (будни 09:00)",
        "  /rem_cron */15 9-18 * * 1-5 проверка логов",
        "  /rem_cron 0 10 1,15 * * выплаты (1 и 15 числа в 10:00)",
        "  /rem_cron 0 18 * * 5 еженедельный отчёт (пятница 18:00)",
        "",
        "/rem_check — напоминание-чеклист с пунктами:",
        "  /rem_check 18:00 Собрать сумку | ключи | зарядка | документы",
        "  /rem_check каждый день 08:00 Утренняя рутина | зарядка | витамины",
        "  — ежедневный: галочки сбрасываются каждое утро",
        "  — придёт со списком, пункты отмечаются кнопками",
        "  — кнопка «Завершить (X/Y)» — прогресс, «✅ Готово» когда всё отмечено",
        "",
        "/remind ближе к вечеру позвонить маме",
        "  — AI сам определит дату и время",
        "",
        "/rem тоже понимает фразы про МЕСТО:",
        "  /rem когда буду дома купить хлеб",
        "  /rem когда уйду с работы написать жене",
        "  — создадут гео-напоминание (см. секцию ниже)",
        "",
        "При срабатывании — кнопки снуза:",
        "  5м · 15м · 30м · 1ч · 3ч · завтра 9/14/20",
        "",
        "━━━ 📋 Списки и поиск ━━━",
        "",
        "/list (alias: /remember) — активные напоминания (нумеруются позициями 1..N)",
        "/list_all (alias: /remember_all) — все (TG + VK)",
        "/next — ближайшие 5",
        "/next_all — по всей группе",
        "/search встреча — поиск везде (напоминания, заметки, задачи, ДР, UPD)",
        "/search_fuzzy пртеча — нечеткий поиск (устойчив к опечаткам)",
        "/find куртки — семантический (векторный) поиск по заметкам, задачам и напоминаниям",
        "/agenda — вопрос о расписании (что на выходных, планы на неделю)",
        "/voicemode [suggest|auto] — режим голоса: черновики команд или автоисполнение",
        "/today_plan — план на сегодня",
        "/week — расписание на неделю",
        "/q — создать через кнопки (с выбором даты)",
        "/menu — клавиатура быстрых действий",
        "/menu_off — скрыть клавиатуру",
        "/undo — отменить последнее действие (5 мин)",
        "",
        "При создании похожего напоминания бот предупредит:",
        "  ⚠️ Похожее уже есть: #ID — текст",
        "",
        "━━━ 🛠 Управление ━━━",
        "",
        "/del N — удалить (N — № из /list; можно и реальный #ID)",
        "/del_all — удалить все",
        "/del_topic — удалить в текущем топике",
        "/pause N [ДД.ММ.ГГГГ ЧЧ:ММ] — пауза до даты (без даты — бессрочно)",
        "/resume #ID — возобновить (по реальному #ID, см. /list_all)",
        "/clone 42 — дублировать",
        "/info N — подробности + кнопки сдвига (N — № из /list)",
        "/edit N завтра 10:00 — изменить время (N — № из /list)",
        "",
        "━━━ ⚙️ Настройки ━━━",
        "",
        "/tz Europe/Moscow — часовой пояс",
        "/quieton 23:00 08:00 — тихие часы",
        "/quietoff — выключить тихие часы",
        "/silent_add — заглушить текущий топик (или /silent_add ID)",
        "/silent_del — вернуть звук топику (или /silent_del ID)",
        "/silent_list — список тихих топиков",
    ])

    part2 = "\n".join([
        "━━━ 📍 Места и гео-напоминания ━━━",
        "",
        "Сохранить место по координатам/адресу:",
        "  /place_add Дом 55.86,38.46",
        "  /place_add Работа Москва, Тверская 1",
        "",
        "Управление местами:",
        "  /places — список сохранённых мест с алиасами",
        "  /place_search аптека — поиск через карты",
        "  /place_edit Дом lat=55.86 lon=38.46 — изменить координаты",
        "  /place_radius Дом 100 — радиус срабатывания (50–5000м, дефолт 200)",
        "  /place_alias Дом домой дом — добавить алиасы (понимает падежи)",
        "  /place_alias_del Дом домой — удалить алиас",
        "  /place_del Дом — удалить место (вместе с алиасами)",
        "",
        "Создание гео-напоминаний (через /rem или /remind):",
        "  /rem когда буду дома купить хлеб",
        "  /rem когда уйду с работы написать жене",
        "  /rem когда вернусь домой полить цветы",
        "  /rem когда буду дома но не раньше 22:00 выпить воду",
        "  /rem когда буду дома вечером сделать зарядку",
        "  /rem когда выйду из офиса заехать в аптеку",
        "",
        "AI распознаёт:",
        "  • триггер: «когда буду/приду» = вход, «когда уйду/выйду» = выход",
        "  • окно: «вечером» (с 18:00), «утром» (06:00–11:00), «после 18», «не раньше 22:00»",
        "",
        "Шарь Live Location в TG чтобы бот видел твоё положение.",
        "При срабатывании — кнопки «✅ Сделано» / «🔄 Через час».",
        "",
        "━━━ 🗺 Маршруты ━━━",
        "",
        "/route ОТ to ДО — построить маршрут (авто/пешком/велик)",
        "  /route Москва to Подольск",
        "  /route Дом to Работа (из /places)",
        "  /route домой to офис (свои алиасы, понимает падежи)",
        "  /route Кремль to МГУ",
        "  /route Тверская 1 до Арбат 10",
        "",
        "Разделители: to, до, →, ->, ;",
        "POI-алиасы: МГУ, Кремль, ВДНХ, аэропорты, вокзалы.",
        "Свои алиасы для /places — через /place_alias.",
        "В ответе — дип-линки в Яндекс.Карты и Google Maps.",
        "",
        "/route_aliases — список маршрутных алиасов",
        "/route_alias_add дом Москва, Тверская 1 — добавить",
        "/route_alias_del дом — удалить",
        "/route_history — последние маршруты",
        "/route_stats — статистика по маршрутам",
        "",
        "━━━ 🤖 AI ━━━",
        "",
        "/gpt Что такое REST API? — быстрый вопрос",
        "/gpt (реплай на текст) — анализ сообщения",
        "/gpt (реплай на фото) — описание фото",
        "/gpt (реплай на голосовое) — транскрипция",
        "/chat — включить режим диалога",
        "  (пишешь без /chat, выход: /chat_off)",
        "/chat_clear — очистить историю",
        "/chat_system Ты senior Python разработчик",
        "/gpt_model — сменить модель",
        "",
        "/translate Hallo, wie geht es?",
        "  — автоопределение → русский",
        "/translate en Привет мир — на английский",
        "",
        "/summarize — резюме (реплай, текст или URL)",
        "/tldr — то же что /summarize",
        "/vision — распознать текст/таблицы с фото (реплай)",
        "/code — генерация и проверка кода (AI)",
        "/photo_edit текст — генерация фото (🎨 Stability + 🌻 fallback)",
        "/photo_edit (реплай) — редактирование фото через AI",
        "/pe — короткий алиас для /photo_edit",
        "  /summarize https://habr.com/ru/post/12345/",
        "/rewrite Мне нужно чтоб вы сделали отчёт",
        "  — 3 варианта: формально / кратко / просто",
        "/idea подарок девушке — 5 идей",
        "/gift_idea имя возраст хобби — идеи подарков",
        "/spell привелегия — проверка правописания",
    ])

    part2b = "\n".join([
        "━━━ 🧪 QA / Тест-дизайн ━━━",
        "",
        "/pairwise",
        "  Браузер: Chrome, Firefox",
        "  ОС: Win, Mac",
        "  — генерация pairwise-таблицы",
        "",
        "/bva Возраст: 18..60 — граничные значения",
        "/equiv Поле email — классы эквивалентности",
        "/testdata Форма регистрации — тестовые данные",
        "/bug Кнопка Сохранить не работает — баг-репорт",
        "/checklist Форма авторизации — чек-лист тестирования (AI)",
        "/qa <вопрос> — QA-эксперт (тест-дизайн, ISTQB)",
        "/testdata <категория> — тест-данные (карты/ИНН/СНИЛС/суммы/даты)",
        "/testcase Загрузка аватара до 5МБ — детальные тест-кейсы (AI)",
        "",
        "━━━ 🟡 1С:Предприятие ━━━",
        "",
        "/1c <вопрос> — помощник по 1С (AI, уровень новичка):",
        "  /1c как создать справочник Клиенты с реквизитом Телефон",
        "  /1c объясни код: Сообщить(\"Привет\")",
        "  /1c запрос по регистру Продажи с группировкой",
        "  /1c (реплай на код) — разобрать построчно",
        "Покрывает: BSL-код, запросы, СКД, шаги в Конфигураторе.",
        "",
        "━━━ 🎤 Голосовые и файлы ━━━",
        "",
        "📥 /dl <ссылка> — скачать видео/аудио по ссылке (YouTube, TikTok, Instagram…):",
        "  /dl audio <ссылка> — только звук (mp3); работает и реплаем на ссылку",
        "/dlq — очередь загрузок (активные + история)",
        "",
        "Голосовое сообщение → распознаётся и:",
        "  · «напомни завтра купить молоко» → /rem",
        "  · «не забудь в 2 часа дня» → /rem через AI",
        "  · «когда буду дома купить хлеб» → /rem (гео)",
        "  · «когда уйду с работы написать жене» → /rem (гео)",
        "  · «найди заметку про X» → /note_find X (только заметки)",
        "  · «найди про X» → /search X (везде: напоминания, заметки, задачи, ДР)",
        "  · «заметка идея для проекта» → /note",
        "  · «разбери купить молоко, позвонить завтра, идея проекта» → /dump (разложит по типам)",
        "  · «таймер на 25 минут» → /timer",
        "  · «рассчитай 15% от 50000» → /calc",
        "  · «конвертируй 100 долларов» → /exchange",
        "  · «нарисуй кота в космосе» → /photo_edit",
        "  · «озвучь привет» → /tts",
        "  · «сгенерируй код» → /code",
        "  · «погода в Сочи» → /weather",
        "  · «статистика» / «дайджест» / «словарь»",
        "  · «бэкап» / «план на сегодня» / «неделю»",
        "  · «удали напоминание про X» → AI ищет → /smart_del",
        "  · «измени напоминание X на завтра» → /smart_edit",
        "  · всё остальное → ответ AI (50+ триггеров)",
        "",
        "PDF / DOCX / TXT → краткое резюме",
        ".ics → импорт из Google Calendar",
        "",
        "━━━ 🎯 Голос как реплай на напоминание ━━━",
        "",
        "Свайпни по сообщению бота с напоминанием → отвечай голосом:",
        "  · «сделано» / «готово» → удалить + undo",
        "  · «через 10 минут» / «через час» / «через полчаса» → snooze",
        "  · «пауза» / «возобнови»",
        "",
        "━━━ 🎬 Голосовые макросы (одна фраза = набор команд) ━━━",
        "",
        "Скажи или напиши имя макроса → выполнится весь его набор команд.",
        "",
        "/macros — текущий список (с кнопками ✏️/🗑/➕)",
        "/macro_add имя | /cmd1 | /cmd2 — создать",
        "  Пример: /macro_add утренняя планёрка | /today_plan | /weather | /list",
        "/macro_del имя — удалить",
        "/macro_show имя — показать содержимое",
    ])

    part3 = "\n".join([
        "━━━ 📝 Заметки ━━━",
        "",
        "🧹 /dump <поток мыслей> — AI разложит на напоминания/задачи/заметки",
        "  /dump купить молоко; позвонить в банк завтра в 11; идея для проекта",
        "  голосом: «разбери / раскидай / разложи …»",
        "",
        "/note Идея для проекта #работа — создать",
        "/notes — все заметки",
        "/notes #работа — по тегу",
        "/all_notes — ВСЕ заметки всех пользователей (только владелец)",
        "/note_show 5 — показать полностью",
        "/note_find проект — поиск только по заметкам (предлоги «про/по/о/об» обрезаются автоматически)",
        "/note_edit 5 Новый текст — редактировать",
        "/note_del 5 — удалить",
        "/note_archive 5 — архивировать (без потери данных)",
        "/note_restore 5 — восстановить из архива",
        "/note_pin 5 — закрепить",
        "/note_tags — все теги",
        "/tag_rename #старый #новый — переименовать тег во всех заметках",
        "/tag_merge #из #в — слить один тег в другой",
        "/note_remind 5 09:00 — напоминание из заметки",
        "/note_upgrade 5 доп. текст — дописать к существующей заметке",
        "/notes_renumber — перенумеровать заметки 1..N (убрать дыры)",
        "Любой текст без команды → сохраняется как заметка",
        "",
        "━━━ ✅ Задачи ━━━",
        "",
        "/todo — главный список",
        "/task <текст> — умный роутер: есть время → напоминание, нет → задача",
        "  /task купить хлеб  — задача в список «главный»",
        "  /task купить хлеб #дом  — задача в список «дом»",
        "  /task !срочно позвонить  — задача с высоким приоритетом (? — низкий)",
        "  /task завтра проверить терминал  — напоминание (день без часа → 9:00)",
        "  /task в субботу проверить  — если выходной/праздник, перенос на ближайший рабочий день",
        "/todo_add Купить молоко — добавить",
        "/todo_add !Срочный баг — высокий приоритет",
        "/todo_add ?Прочитать статью — низкий",
        "/todo_add Дизайн #проект — в список «проект»",
        "/todo_deadline 5 завтра 18:00 — установить дедлайн задачи",
        "/todo_done 5 — отметить задачу выполненной",
        "/todo_del 5 — удалить задачу",
        "/todo_lists — все списки",
        "/todos_renumber — перенумеровать задачи 1..N по спискам",
        "(выполнить/удалить задачу — кнопки в /todo или в Mini App)",
        "",
        "━━━ 🛒 Покупки ━━━",
        "",
        "/buy хлеб, молоко — добавить в список покупок (через запятую)",
        "/shop — показать список",
        "/bought 3 — отметить купленным (можно несколько: /bought 1 3 5)",
        "/shop_clear — убрать купленное",
        "(список общий с вкладкой 🛒 Купить в Mini App)",
        "",
        "━━━ ☕ Заказы кафе ━━━",
        "",
        "/order — набор заказа построчно (по умолчанию «Никита»):",
        "  /order Аня — старт заказа для человека",
        "  — после команды отправь позицию текстом или голосом",
        "  — кнопки: ☑/✅ отметить, ✏️ изменить, 🗑 удалить",
        "  — «➕ Добавить» для следующей позиции",
        "  — «✅ Готово» убирает выданные, остальные остаются",
        "/orders — все заказы по людям + кнопки открыть/удалить",
        "",
        "━━━ ✅ Чек-листы ━━━",
        "",
        "/check [название] — создать/открыть чек-лист (по умолчанию «Чек-лист»):",
        "  /check Покупки — создать список «Покупки»",
        "  — после команды шли пункты подряд (текстом или голосом)",
        "  — /stop_typing — закончить ввод пунктов",
        "  — кнопки: ☑/✅ отметить, ✏️ изменить, 🗑 удалить, ➕ добавить",
        "  — «✅ Отметить всё» — проставить все галочки",
        "  — «⏰ Напомнить» — напоминание (разовое/ежедневное); при срабатывании",
        "    придёт сам чек-лист с актуальными галочками и кнопками",
        "  — «✅ Готово» закрывает, отметки сохраняются",
        "/checks — все чек-листы + кнопки открыть/удалить",
        "/shop — список покупок (быстрый чек-лист «Покупки»)",
        "(для QA AI-чек-листа см. /checklist в разделе QA)",
        "",
        "━━━ 🎂 Дни рождения ━━━",
        "",
        "/birthday_add Маша 15.03",
        "/birthday_add Петя 22.07.1995 — с годом",
        "/birthday_add Илья Михалин сегодня — или «завтра»",
        "  (ФИО автоматически склоняется: «ДР Ильи Михалина»)",
        "/birthdays — список",
        "/birthdays март — за месяц",
        "/birthday_del Маша — удалить (можно без префикса ДР)",
        "/birthday_edit Маша имя=Мария — редактировать",
        "/birthday_remind Маша 3 10:00 — за 3 дня в 10:00",
        "/birthday_test — проверить уведомления вручную",
        "/export_ics birthday — экспорт в .ics",
        "",
        "Гостевой доступ к дням рождения (только владелец):",
        "  /add_guest <id> — дать человеку доступ к своим ДР",
        "  /del_guest <id> — убрать доступ",
        "  /guests — список гостей",
        "  (гость узнаёт свой id командой /id; видит только свои ДР)",
        "",
        "Авто-уведомления приходят в 07:30 за 4, 3, 2, 1 день и в сам день.",
        "",
        "━━━ 📰 Дайджест ━━━",
        "",
        "/digest — получить сейчас",
        "/digest_on — включить",
        "/digest_off — выключить",
        "/digest_time 09:30 — время отправки",
        "/digest_status — текущие настройки",
        "/digest_city Ногинск — город прогноза погоды",
        "/health — health-дайджест: боты, CPU, RAM, диск за 7д (авто: Пн 09:00)",
        "/health_on /health_off — вкл/выкл авто",
        "/health_when Пн 09:00 — расписание автопоста",
        "/health_status — настройки health",
    ])
    part4 = "\n".join([
        "━━━ 🌤 Погода и курсы ━━━",
        "",
        "/weather — Москва",
        "/weather Сочи — выбранный город",
        "/rate USD — курс конкретной валюты",
        "/rates — все курсы",
        "/exchange 100 USD — конвертация",
        "",
        "━━━ 🔧 Утилиты ━━━",
        "",
        "/calc 15% от 50000 — калькулятор",
        "/timer 25 — таймер 25 мин",
        "/timer 1ч30м — формат с часами",
        "/random пицца|суши|бургер — случайный выбор",
        "/start — запустить секундомер",
        "/stop — остановить секундомер",
        "/game — NP Runner 🎮",
        "",
        "━━━ 📚 Словарь ━━━",
        "",
        "/word serendipity — добавить слово",
        "/words — все слова",
        "/words_del слово — удалить",
        "/word_quiz — тест на запоминание",
        "",
        "━━━ 📊 UPD и шаблоны ━━━",
        "",
        "/upd — создать запись",
        "/upd_templates — шаблоны",
        "/upd_del_template имя — удалить шаблон",
        "/upd_values — значения",
        "/today — UPD за сегодня",
        "/tomorrow — UPD за завтра",
        "/data — данные UPD",
        "",
        "━━━ 🔐 Хранилище паролей ━━━",
        "",
        "/vault_init пароль — задать мастер-пароль (один раз)",
        "/vault_unlock пароль — разблокировать на неделю",
        "/vault_lock — заблокировать сразу",
        "/vault — список записей",
        "/vault номер — название записи (пароль смотреть в MiniApp)",
        "/vault_add — отключено, добавление через MiniApp",
        "/vault_del номер — удалить запись",
        "/vault_passwd старый | новый — сменить мастер-пароль",
        "/vault_hint [текст] — подсказка к паролю (показать/задать)",
        "",
        "Записи шифруются AES-GCM, мастер-пароль нигде не хранится.",
        "Пароли показываются только в MiniApp (вкладка 🔐 Пароли):",
        "там расшифровка идёт на устройстве, а не на сервере.",
        "Забыл мастер-пароль — данные не восстановить.",
        "",
        "━━━ 🛡 Админ ━━━",
        "",
        "/admin — панель ссылок (Dashboard, Grafana, Bots Monitor)",
        "/tunnel — публичный HTTPS-URL (Tailscale Funnel)",
        "/dash — короткая ссылка на дашборд",
        "/app — открыть Mini App (заметки/задачи)",
        "/gitpush — выполнить ~/gitpush.sh (вывод в чат)",
        "/diagnose — выполнить ~/diagnose_all.sh",
        "restore.sh [архив] [-y] — восстановление из бэкапа (с сервера, полный/данные)",
        "/smoke — smoke-тест (синтаксис/импорт/регистрация/файлы)",
        "/restart_tg — перезапустить TG-бота (с подтверждением)",
        "",
        "━━━ ⚙️ Система ━━━",
        "",
        "/status — статус",
        "/stats — статистика",
        "/server — состояние VPS",
        "/uptime — время работы",
        "/doctor [fix] — проверка целостности данных (напоминания, теги, ДР, FTS)",
        "/export — выгрузка данных",
        "/backup — резервная копия данных",
        "/log — логи",
        "/archive_stats — статистика напоминаний (актив/disabled/архив)",
        "/archive_now — запустить архивацию сейчас",
        "/archive_restore ID — вернуть напоминание из архива",
        "/ping_bot — проверка бота",
        "/ping_meet — пинг встречи",
        "/meet — ссылка на встречу (default) + кнопки",
        "/meet work — именованная встреча «work»",
        "/meet_list — список всех встреч",
        "/meet_set <url> — задать/изменить default",
        "/meet_set work <url> — задать/изменить именованную",
        "/meet_del [имя] — удалить (default или именованную)",
        "",
        "Имя встречи — первое слово после /meet_set, перед ссылкой:",
        "  /meet_set https://... → встреча default (без имени)",
        "  /meet_set work https://... → встреча «work»",
        "  /meet_set созвон https://... → можно по-русски",
        "Имя не зависит от регистра. Под ссылкой — кнопки 📋/✏️/🗑.",
        "/tts текст — озвучить текст (или реплай)",
        "/tts_url URL — озвучить основной текст страницы",
        "/read URL — озвучить статью целиком (частями)",
        "/youtube URL — транскрипция + резюме видео",
        "/debate тема — за и против по теме",
        "/paper URL — резюме научной статьи",
        "/gpt_voice вопрос — AI ответ + озвучка",
        "/voice_set м|ж — сменить голос TTS",
        "",
        "━━━ 🔍 Inline ━━━",
        "",
        "@npostnov_notesbot — в любом чате:",
        "  @npostnov_notesbot курс доллара",
        "  @npostnov_notesbot погода Москва",
    ])
    return [part1, part2, part2b, part3, part4]


_HELP_TITLES = [
    "Напоминания · Списки · Управление · Настройки",
    "Места/гео · Маршруты · AI",
    "QA · 1С · Голос · Макросы",
    "Заметки · Задачи · ДР · Дайджест",
    "Погода · Утилиты · Словарь · UPD · Админ · Система",
]


def _help_nav_kb(page: int, total: int):
    row = []
    if page > 0:
        row.append(InlineKeyboardButton("◀ Назад", callback_data=f"help_page:{page-1}"))
    if page < total - 1:
        row.append(InlineKeyboardButton("Вперёд ▶", callback_data=f"help_page:{page+1}"))
    return InlineKeyboardMarkup([row]) if row else None


async def _send_help_search(update, context, query: str) -> None:
    """Двухрежимный поиск: /help <команда> -> блок команды; /help <тема> -> раздел(ы)."""
    import re as _re
    pages = _build_help_pages()
    text = "\n".join(pages)
    lines = text.split("\n")
    msg = update.message or update.effective_message
    q = query.strip().lstrip("/").lower()

    def _send(_t: str):
        return msg.reply_text(_t, link_preview_options=LinkPreviewOptions(is_disabled=True))

    cmd_re = _re.compile(r"^(/[a-zA-Zа-яА-Я_]+)")
    cmd_block_start = None
    for idx, ln in enumerate(lines):
        m = cmd_re.match(ln)
        if m:
            name = m.group(1).lstrip("/").lower()
            if name == q or name.startswith(q + "_"):
                cmd_block_start = idx
                break
    if cmd_block_start is not None:
        block = [lines[cmd_block_start]]
        j = cmd_block_start + 1
        while j < len(lines):
            nxt = lines[j]
            if cmd_re.match(nxt) or "━" in nxt:
                break
            block.append(nxt)
            j += 1
        body = "\n".join(block).rstrip()
        await _send(f"📋 Команда /{q}:\n\n{body}")
        return

    sections = []
    cur_title = "Общее"
    cur_lines = []
    for ln in lines:
        if "━" in ln:
            if cur_lines:
                sections.append((cur_title, cur_lines))
            cur_title = ln.replace("━", "").strip()
            cur_lines = []
        else:
            cur_lines.append(ln)
    if cur_lines:
        sections.append((cur_title, cur_lines))

    # Приоритет: разделы, где запрос в ЗАГОЛОВКЕ (самые релевантные).
    title_hits = [(t, sl) for t, sl in sections if q in t.lower()]
    if title_hits:
        hits = title_hits
    else:
        # иначе — по телу, но не больше 3 разделов (чтобы не раздувать)
        body_hits = []
        for title, sec_lines in sections:
            joined = (title + "\n" + "\n".join(sec_lines)).lower()
            if q in joined:
                body_hits.append((title, sec_lines))
        hits = body_hits[:3]

    if not hits:
        await _send(
            f"🔍 По запросу «{query}» ничего не найдено.\n"
            f"Попробуйте имя команды (/help rem) или тему (/help напоминания), "
            f"либо полную справку: /help"
        )
        return

    parts = []
    for title, sec_lines in hits:
        sec_text = "\n".join(sec_lines).strip()
        parts.append(f"━━━ {title} ━━━\n{sec_text}")
    out = f"🔍 По запросу «{query}» — разделов: {len(hits)}\n\n" + "\n\n".join(parts)
    if len(out) > 3800:
        out = out[:3800].rstrip() + "\n\n… (обрезано). Уточните запрос или /help."
    await _send(out)


def _split_help(text: str, limit: int = 3800) -> list:
    """Страница длиннее лимита Telegram (4096) не отправлялась вовсе: владелец получал гостевую справку.
    Режем по разделам «━━━», а раздел длиннее лимита — по строкам."""
    if len(text) <= limit:
        return [text]
    import re as _re
    chunks, cur = [], ""
    for block in _re.split(r"\n(?=━━━)", text):
        add = block if not cur else "\n" + block
        if cur and len(cur) + len(add) > limit:
            chunks.append(cur)
            cur = block
        else:
            cur += add
    if cur:
        chunks.append(cur)
    out = []
    for c in chunks:
        while len(c) > limit:
            k = c.rfind("\n", 0, limit)
            k = k if k > 0 else limit
            out.append(c[:k])
            c = c[k:].lstrip("\n")
        out.append(c)
    return out


def _help_paged() -> tuple:
    """→ (страницы, заголовки) с учётом нарезки длинных страниц."""
    pages, titles = [], []
    for i, part in enumerate(_build_help_pages()):
        title = _HELP_TITLES[i] if i < len(_HELP_TITLES) else ""
        chunks = _split_help(part)
        for j, ch in enumerate(chunks):
            pages.append(ch)
            titles.append(title + (f" ({j + 1}/{len(chunks)})" if len(chunks) > 1 else ""))
    return pages, titles


async def _send_help_page(update, context, page: int, edit: bool = False) -> None:
    pages, titles = _help_paged()
    total = len(pages)
    page = max(0, min(page, total - 1))
    title = titles[page]
    text = f"📖 Справка — стр. {page+1}/{total}\n{title}\n\n" + pages[page]
    kb = _help_nav_kb(page, total)
    if edit and update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, reply_markup=kb,
                link_preview_options=LinkPreviewOptions(is_disabled=True))
        except Exception:
            pass
    else:
        msg = update.message or update.effective_message
        await msg.reply_text(text, reply_markup=kb,
            link_preview_options=LinkPreviewOptions(is_disabled=True))


_GUEST_HELP = "\n".join([
    "📖 СПРАВКА (гостевой доступ)",
    "",
    "Вам доступна функция дней рождения. Вы видите только свои записи —",
    "данные владельца бота вам недоступны.",
    "",
    "━━━ 🎂 Дни рождения ━━━",
    "",
    "/birthday_add Маша 15.03 — добавить",
    "/birthday_add Петя 22.07.1995 — с годом",
    "/birthdays — список ваших ДР",
    "/birthdays март — за месяц",
    "/birthday_del Маша — удалить",
    "/birthday_edit Маша имя=Мария — редактировать",
    "/birthday_remind Маша 3 10:00 — напомнить за 3 дня",
    "",
    "Авто-уведомления приходят в 07:30 за 4, 3, 2, 1 день и в сам день.",
    "",
    "/id — показать ваш Telegram ID",
])


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Владельцу — полная справка (страницы), гостю — короткая по ДР.
    user = update.effective_user
    uid = user.id if user else None
    try:
        from config import is_allowed
        allowed = is_allowed(uid, context.bot_data)
    except Exception:
        allowed = False
    if allowed:
        # раньше ошибка отправки (например, слишком длинная страница) молча показывала владельцу гостевую справку
        _query = " ".join(context.args).strip().lower() if context.args else ""
        if _query:
            await _send_help_search(update, context, _query)
        else:
            await _send_help_page(update, context, 0)
        return
    # не владелец -> гостевая справка
    msg = update.message or update.effective_message
    await msg.reply_text(_GUEST_HELP,
        link_preview_options=LinkPreviewOptions(is_disabled=True))


async def cb_help_page(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    try:
        page = int((q.data or "help_page:0").split(":")[1])
    except (ValueError, IndexError):
        page = 0
    await _send_help_page(update, context, page, edit=True)

async def cmd_ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    user = update.effective_user
    msg = update.effective_message
    logging.info(
        "ping | chat_id=%s | thread_id=%s",
        getattr(chat, "id", None),
        getattr(msg, "message_thread_id", None),
    )
    user_tz = _user_tz(context.application.bot_data, int(user.id)) if user else TZ
    now_local = datetime.now(tz=user_tz)
    now_utc = datetime.now(tz=UTC)
    import subprocess as _sp
    _raw = _sp.run(["systemctl", "show", "united_bot", "--property=ActiveEnterTimestamp"],
                   capture_output=True, text=True).stdout.strip()
    _since = _raw.split("=", 1)[-1].strip() if "=" in _raw else "?"
    try:
        _started = datetime.strptime(_since.rsplit(" ", 1)[0], "%a %Y-%m-%d %H:%M:%S")
        _delta = now_local.replace(tzinfo=None) - _started
        _h, _r = divmod(int(_delta.total_seconds()), 3600)
        _up = f"{_h}ч {_r // 60}м"
    except Exception:
        _up = _since
    text = "\n".join([
        "✅  OK",
        f"Local: {now_local.strftime('%Y-%m-%d %H:%M:%S')} ({user_tz.key})",
        f"UTC:   {now_utc.strftime('%Y-%m-%d %H:%M:%S')} (UTC)",
        f"Uptime: {_up}",
    ])
    await send_to_context(update, context, text)

async def cmd_ping_meet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    relay_status = context.application.bot_data.get("relay_status")
    relay_task = context.application.bot_data.get("relay_task")

    if not isinstance(relay_status, dict):
        await send_to_context(update, context, "⚠️ Статус relay_meetings недоступен.")
        return

    configured = bool(relay_status.get("configured"))
    running = bool(relay_status.get("running"))

    if isinstance(relay_task, asyncio.Task) and relay_task.done():
        running = False

    if not configured:
        await send_to_context(
            update,
            context,
            "⚠️ relay_meetings не настроен.\n"
            "Проверьте файлы: tg_api_id.txt, tg_api_hash.txt, source_chat_id.txt, "
            "dest_chat_id.txt, dest_topic_id.txt, bot_token.txt.",
        )
        return

    source_chat_id = relay_status.get("source_chat_id")
    source_title = relay_status.get("source_title")
    source_resolved_id = relay_status.get("source_resolved_id")
    dest_chat_id = relay_status.get("dest_chat_id")
    dest_chat_title = relay_status.get("dest_chat_title")
    dest_topic_id = relay_status.get("dest_topic_id")
    dest_topic_title = relay_status.get("dest_topic_title")
    account_id = relay_status.get("account_id")
    account_username = relay_status.get("account_username")
    last_error = relay_status.get("last_error")

    if account_username:
        account_line = f"Аккаунт: @{account_username} (id={account_id})"
    elif account_id is not None:
        account_line = f"Аккаунт: id={account_id}"
    else:
        account_line = "Аккаунт: не определён"

    source_name = source_title or "<не удалось определить>"
    source_line = f"Слушает: {source_name} | raw_id={source_chat_id}"
    if source_resolved_id is not None:
        source_line += f" | resolved_id={source_resolved_id}"

    dest_group_name = dest_chat_title or "<не удалось определить>"
    dest_line = f"Пересылает в группу: {dest_group_name} | chat_id={dest_chat_id}"
    if dest_topic_id is not None:
        dest_topic_name = dest_topic_title or "<не удалось определить>"
        dest_line += f" | тема: {dest_topic_name} | topic_id={dest_topic_id}"
    else:
        dest_line += " | тема: <общий чат>"

    lines = [
        "✅ relay_meetings работает" if running else "❌ relay_meetings не работает",
        account_line,
        source_line,
        dest_line,
    ]
    if last_error and not running:
        lines.append(f"Последняя ошибка: {last_error}")

    await send_to_context(update, context, "\n".join(lines))


async def cmd_meet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    logging.info(
        "cmd=/meet | chat_id=%s | user_id=%s | thread_id=%s | text=%r",
        ctx.chat_id, ctx.user_id, ctx.thread_id, ctx.message.text,
    )
    meet_url = str(context.application.bot_data.get("meet_url", "")).strip()
    if not meet_url:
        await send_to_context(update, context, "MEET_URL не задан. Проверьте meet_url.txt рядом с Bot.py.")
        return
    await send_to_context(update, context, meet_url)


async def cmd_meet_set(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/meet_set <url> — задать или изменить ссылку на встречу."""
    ctx = _extract_context(update)
    if ctx is None:
        return
    text = ctx.message.text or ""
    url = re.sub(r"^/meet_set\S*\s*", "", text, count=1).strip()
    if not url:
        await send_to_context(update, context,
            "Использование: /meet_set <ссылка>\nПример: /meet_set https://meet.google.com/abc-defg-hij")
        return
    if not re.match(r"^https?://", url, re.IGNORECASE):
        await send_to_context(update, context, "Ссылка должна начинаться с http:// или https://")
        return
    path = BASE_DIR / "meet_url.txt"
    try:
        path.write_text(url, encoding="utf-8")
        context.application.bot_data["meet_url"] = url
        await send_to_context(update, context, f"✅ Ссылка на встречу сохранена:\n{url}")
    except Exception as e:
        logging.exception("meet_set error: %r", e)
        await send_to_context(update, context, f"❌ Ошибка сохранения: {e}")


async def cmd_meet_del(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/meet_del — удалить ссылку на встречу."""
    ctx = _extract_context(update)
    if ctx is None:
        return
    path = BASE_DIR / "meet_url.txt"
    try:
        if path.exists():
            path.write_text("", encoding="utf-8")
        context.application.bot_data["meet_url"] = ""
        await send_to_context(update, context, "🗑 Ссылка на встречу удалена.")
    except Exception as e:
        logging.exception("meet_del error: %r", e)
        await send_to_context(update, context, f"❌ Ошибка удаления: {e}")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_tz = _user_tz(context.application.bot_data, int(update.effective_user.id)) if update.effective_user else TZ
    now_local = datetime.now(tz=user_tz)
    key = _timer_key(update)
    timers: dict = context.application.bot_data.setdefault("timers", {})
    timers[key] = now_local
    await send_to_context(update, context, "Счетчик запущен")


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_tz = _user_tz(context.application.bot_data, int(update.effective_user.id)) if update.effective_user else TZ
    now_local = datetime.now(tz=user_tz)
    key = _timer_key(update)
    timers: dict = context.application.bot_data.setdefault("timers", {})
    started_at = timers.get(key)
    if started_at is None:
        await send_to_context(update, context, "Сначала вызовите /start.")
        return
    await send_to_context(update, context, format_duration_hm(now_local - started_at))


# ─── /tz — per-user timezone ─────────────────


async def cmd_tz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    db: Db = context.application.bot_data["db"]
    args = context.args

    if not args:
        current = await db.get_user_tz(ctx.user_id)
        now_local = datetime.now(tz=ZoneInfo(current))
        await send_to_context(
            update, context,
            f"Ваш часовой пояс: {current}\nТекущее время: {now_local.strftime('%Y-%m-%d %H:%M:%S')}",
        )
        return

    tz_key = args[0].strip()
    try:
        test_tz = ZoneInfo(tz_key)
        _ = datetime.now(tz=test_tz)
    except Exception:
        await send_to_context(
            update, context,
            f"Неизвестный часовой пояс: {tz_key}\n"
            "Примеры: Europe/Moscow, US/Eastern, Asia/Tokyo, UTC",
        )
        return

    await db.set_user_tz(ctx.user_id, tz_key)
    # Update in-memory cache
    user_tz_map: dict = context.application.bot_data.setdefault("user_tz", {})
    user_tz_map[ctx.user_id] = tz_key
    now_local = datetime.now(tz=ZoneInfo(tz_key))
    await send_to_context(
        update, context,
        f"Часовой пояс установлен: {tz_key}\nТекущее время: {now_local.strftime('%Y-%m-%d %H:%M:%S')}",
    )


# ─── /export ─────────────────────────────────


async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return

    db: Db = context.application.bot_data["db"]
    user_tz = _user_tz(context.application.bot_data, ctx.user_id)
    rows = await db.list_all_by_user(ctx.user_id)

    if not rows:
        await send_to_context(update, context, "У вас нет активных или приостановленных напоминаний.")
        return

    lines = [f"📋 Экспорт напоминаний ({len(rows)} шт.)", ""]
    for i, r in enumerate(rows, start=1):
        status = "⏸" if r.enabled == ENABLED_PAUSED else "✅"
        tid = f" [topic={r.thread_id}]" if r.thread_id is not None else ""
        lines.append(
            f"{i}. {status} #{r.id} | {render_kind(r)} | "
            f"след: {utc_ts_to_local_str(r.next_run_utc_ts, user_tz)}{tid}\n"
            f"   {r.text}"
        )

    text = "\n".join(lines)
    if len(text) <= 4000:
        await send_to_context(update, context, text)
        return

    for i in range(0, len(text), 4000):
        await send_to_context(update, context, text[i:i + 4000])

async def cmd_clone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return
    args = context.args
    if len(args) != 1:
        await send_to_context(update, context, "Формат: /clone ID")
        return
    try:
        rid = int(args[0])
        if rid <= 0:
            raise ValueError("id")
    except ValueError:
        await send_to_context(update, context, "ID должен быть числом > 0.")
        return
    db: Db = context.application.bot_data["db"]
    orig = await db.get_by_id(rid)
    if orig is None or orig.user_id != ctx.user_id:
        await send_to_context(update, context, "Напоминание не найдено или создано не вами.")
        return

    created = now_utc_ts()
    user_tz = _user_tz(context.application.bot_data, ctx.user_id)
    now_local = datetime.now(tz=user_tz)

    # Recalculate next_run based on kind
    if orig.kind == KIND_ONCE:
        next_ts = max(orig.next_run_utc_ts, now_utc_ts() + 60)
        new_id = await db.add_once(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, next_ts, created)
    elif orig.kind == KIND_EVERY and orig.interval_seconds:
        next_ts = now_utc_ts() + orig.interval_seconds
        new_id = await db.add_every(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, orig.interval_seconds, next_ts, created)
    elif orig.kind == KIND_WEEKDAYS and orig.weekday_time_hhmm:
        t = parse_hhmm(orig.weekday_time_hhmm)
        nxt = next_weekday_occurrence(now_local, t)
        new_id = await db.add_weekdays(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, orig.weekday_time_hhmm, int(nxt.astimezone(UTC).timestamp()), created)
    elif orig.kind == KIND_WEEKLY and orig.weekday_time_hhmm:
        wd, t = decode_weekly_spec(orig.weekday_time_hhmm)
        nxt = next_weekday_at(now_local, wd, t)
        new_id = await db.add_weekly(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, orig.weekday_time_hhmm, int(nxt.astimezone(UTC).timestamp()), created)
    elif orig.kind == KIND_MONTHLY and orig.weekday_time_hhmm:
        day, t = decode_monthly_spec(orig.weekday_time_hhmm)
        nxt = next_monthly_at(now_local, day, t)
        new_id = await db.add_monthly(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, orig.weekday_time_hhmm, int(nxt.astimezone(UTC).timestamp()), created)
    elif orig.kind == KIND_YEARLY and orig.weekday_time_hhmm:
        mo, d, t = decode_yearly_spec(orig.weekday_time_hhmm)
        nxt = next_yearly_at(now_local, mo, d, t)
        new_id = await db.add_yearly(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, orig.weekday_time_hhmm, int(nxt.astimezone(UTC).timestamp()), created)
    elif orig.kind == KIND_MULTI_WEEKLY and orig.weekday_time_hhmm:
        wds, t = decode_multi_weekly_spec(orig.weekday_time_hhmm)
        nxt = next_multi_weekday_at(now_local, wds, t)
        new_id = await db.add_multi_weekly(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, orig.weekday_time_hhmm, int(nxt.astimezone(UTC).timestamp()), created)
    else:
        next_ts = max(orig.next_run_utc_ts, now_utc_ts() + 60)
        new_id = await db.add_once(ctx.chat_id, ctx.user_id, ctx.thread_id, orig.text, next_ts, created)

    await wake_poller(context.application)
    await send_to_context(
        update, context,
        f"Напоминание #{rid} скопировано → #{new_id}.",
        reply_markup=reminder_actions_kb(new_id, orig.text, include_hide=True),
    )


# ─── /info ───────────────────────────────────


async def cmd_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = _extract_context(update)
    if ctx is None:
        return

    args = context.args
    if len(args) != 1:
        await send_to_context(update, context, "Формат: /info ID")
        return

    rid = resolve_rid(context, args[0])
    if rid is None:
        await send_to_context(update, context, "Укажи номер из /list (или ID).")
        return

    db: Db = context.application.bot_data["db"]
    r = await db.get_by_id(rid)
    if r is None or r.user_id != ctx.user_id or r.chat_id != ctx.chat_id:
        await send_to_context(update, context, "Напоминание не найдено.")
        return

    user_tz = _user_tz(context.application.bot_data, ctx.user_id)
    status_map = {
        ENABLED_ACTIVE: "✅ Активно",
        ENABLED_PAUSED: "⏸ На паузе",
        ENABLED_DISABLED: "🗑 Удалено",
    }
    status = status_map.get(r.enabled, f"? ({r.enabled})")
    created_str = utc_ts_to_local_str(r.created_at_utc_ts, user_tz)
    next_str = utc_ts_to_local_str(r.next_run_utc_ts, user_tz)
    tid = str(r.thread_id) if r.thread_id is not None else "—"

    lines = [
        f"📌 Напоминание #{r.id}",
        f"Статус: {status}",
        f"Тип: {render_kind(r)}",
        f"Текст: {r.text}",
        f"Следующее: {next_str}",
        f"Создано: {created_str}",
        f"Chat: {r.chat_id} | User: {r.user_id} | Topic: {tid}",
    ]

    if r.interval_seconds is not None:
        lines.append(f"Интервал: {_format_interval(r.interval_seconds)}")
    if r.weekday_time_hhmm:
        lines.append(f"Спецификация: {r.weekday_time_hhmm}")

    await send_to_context(
        update,
        context,
        "\n".join(lines),
        reply_markup=reminder_actions_kb(rid, r.text, enabled=r.enabled),
    )


async def cmd_add_cron(update, context) -> None:
    """/rem_cron <m> <h> <dom> <mon> <dow> <text> — cron-style recurring reminder."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    msg = update.effective_message
    if msg is None:
        return
    raw = (msg.text or "").strip()
    parts = raw.split(maxsplit=6)
    if len(parts) < 7:
        await msg.reply_text(
            "Использование: /rem_cron <минута> <час> <день_месяца> <месяц> <день_недели> <текст>\n"
            "Примеры:\n"
            "  /rem_cron 0 9 * * 1-5 утренний стендап (будни 09:00)\n"
            "  /rem_cron */15 * * * * проверять логи (каждые 15 мин)\n"
            "  /rem_cron 0 18 * * 5 еженедельный отчёт (пятница 18:00)\n"
            "  /rem_cron 30 7 1 * * первое число, отчёт (1 число, 07:30)",
        )
        return
    expr = " ".join(parts[1:6])
    text = parts[6].strip()
    try:
        ok = croniter.is_valid(expr)
    except Exception:
        ok = False
    if not ok:
        await msg.reply_text(f"❌ Неверное cron-выражение: <code>{expr}</code>", parse_mode="HTML")
        return

    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    thread_id = msg.message_thread_id

    # Resolve user TZ (best-effort). Раньше db не был определён → всегда Москва
    try:
        db = context.application.bot_data["db"]
        tz_key = await db.get_user_tz(user_id)
    except Exception:
        tz_key = "Europe/Moscow"
    try:
        user_tz = ZoneInfo(tz_key)
    except Exception:
        user_tz = ZoneInfo("Europe/Moscow")

    now_local = datetime.now(tz=user_tz)
    try:
        nxt = croniter(expr, now_local).get_next(datetime)
    except Exception as e:
        await msg.reply_text(f"❌ Не удалось вычислить следующее срабатывание: {e}")
        return

    next_utc_ts = int(nxt.astimezone(ZoneInfo("UTC")).timestamp())
    created = now_utc_ts()
    db: Db = context.application.bot_data["db"]
    new_id = await db.add_cron(
        chat_id, user_id, thread_id, text, expr, next_utc_ts, created,
    )
    pretty = nxt.strftime("%d.%m.%Y %H:%M")
    await msg.reply_text(
        f"✅ Cron-напоминание #{new_id} создано\n"
        f"Расписание: <code>{expr}</code>\n"
        f"Следующее срабатывание: <b>{pretty}</b> ({tz_key})\n"
        f"Текст: {text}",
        parse_mode="HTML",
    )
