"""
test_subs.py — подписки и регулярные платежи (subs_addon).

Покрывает: прокрутку дат (31-е, 29 февраля), первую дату по якорю, пересчёт
в месяц, разбор типовых фраз, изоляцию по uid, логику напоминаний pre/day,
отметку «оплачено».
"""
from __future__ import annotations

import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, "/root/telegram_bot")

import subs_core as S


# ── даты ──────────────────────────────────────────────────────────────

class TestAdvance:
    def test_month_31_does_not_drift(self):
        d = date(2026, 1, 31)
        d = S.advance(d, "month", 31)
        assert d == date(2026, 2, 28)
        d = S.advance(d, "month", 31)
        assert d == date(2026, 3, 31)  # вернулись к 31-му, а не застряли на 28

    def test_month_leap(self):
        assert S.advance(date(2028, 1, 30), "month", 30) == date(2028, 2, 29)

    def test_month_december_rollover(self):
        assert S.advance(date(2026, 12, 15), "month", 15) == date(2027, 1, 15)

    def test_year_feb29(self):
        assert S.advance(date(2028, 2, 29), "year", 29, 2) == date(2029, 2, 28)
        assert S.advance(date(2031, 2, 28), "year", 29, 2) == date(2032, 2, 29)

    def test_week_and_days(self):
        assert S.advance(date(2026, 10, 1), "week") == date(2026, 10, 8)
        assert S.advance(date(2026, 10, 1), "days:30") == date(2026, 10, 31)

    def test_unknown_period(self):
        with pytest.raises(ValueError):
            S.advance(date(2026, 1, 1), "fortnight")


class TestFirstCharge:
    def test_month_later_this_month(self):
        assert S.first_charge(date(2026, 10, 1), "month", 15, None) == date(2026, 10, 15)

    def test_month_today(self):
        assert S.first_charge(date(2026, 10, 15), "month", 15, None) == date(2026, 10, 15)

    def test_month_passed(self):
        assert S.first_charge(date(2026, 10, 16), "month", 15, None) == date(2026, 11, 15)

    def test_month_31_in_short_month(self):
        assert S.first_charge(date(2026, 11, 1), "month", 31, None) == date(2026, 11, 30)

    def test_year(self):
        assert S.first_charge(date(2026, 10, 1), "year", 12, 3) == date(2027, 3, 12)
        assert S.first_charge(date(2026, 2, 1), "year", 12, 3) == date(2026, 3, 12)

    def test_no_anchor_one_period_ahead(self):
        assert S.first_charge(date(2026, 10, 1), "month", None, None) == date(2026, 11, 1)

    def test_roll_forward(self):
        d = S.roll_forward(date(2026, 1, 15), date(2026, 4, 2), "month", 15, None)
        assert d == date(2026, 4, 15)


class TestMoney:
    def test_monthly_equivalent(self):
        assert S.monthly_equivalent(1200, "year") == 100
        assert S.monthly_equivalent(399, "month") == 399
        assert S.monthly_equivalent(120, "week") == pytest.approx(520)

    def test_totals_by_currency_skip_paused(self):
        subs = [
            {"amount": 399, "period": "month", "currency": "RUB", "status": "active"},
            {"amount": 1200, "period": "year", "currency": "RUB", "status": "active"},
            {"amount": 5, "period": "month", "currency": "USD", "status": "active"},
            {"amount": 999, "period": "month", "currency": "RUB", "status": "paused"},
        ]
        assert S.monthly_totals(subs) == {"RUB": 499, "USD": 5}

    def test_fmt_money(self):
        assert S.fmt_money(1248, "RUB") == "1 248 ₽"
        assert S.fmt_money(9.99, "USD") == "9.99 $"


# ── разбор фраз ───────────────────────────────────────────────────────

@pytest.mark.parametrize("text,exp", [
    ("яндекс плюс 399 каждый месяц 15-го",
     dict(name="Яндекс плюс", amount=399, currency="RUB", period="month", anchor_day=15)),
    ("icloud 149 в год 12.03",
     dict(name="Icloud", amount=149, period="year", anchor_day=12, anchor_month=3)),
    ("vps 5$ ежемесячно 3 числа за 3 дня",
     dict(name="Vps", amount=5, currency="USD", anchor_day=3, remind_before=3)),
    ("Spotify 9.99 usd в месяц",
     dict(name="Spotify", amount=9.99, currency="USD", period="month")),
    ("кинопоиск 299 руб",
     dict(name="Кинопоиск", amount=299, currency="RUB", period="month", anchor_day=None)),
    ("Яндекс 360 299 в месяц 1-го",
     dict(name="Яндекс 360", amount=299, anchor_day=1)),
    ("аренда гаража 3000 каждую неделю",
     dict(name="Аренда гаража", amount=3000, period="week")),
    ("уборка 2500 каждые 14 дней",
     dict(name="Уборка", amount=2500, period="days:14")),
    ("chatgpt 20 € ежемесячно",
     dict(name="Chatgpt", amount=20, currency="EUR")),
    ("интернет 650,50 р 25 числа",
     dict(name="Интернет", amount=650.5, anchor_day=25)),
])
def test_parse(text, exp):
    d = S.parse_sub_text(text)
    assert d is not None, text
    for k, v in exp.items():
        assert d[k] == v, (text, k, d)


@pytest.mark.parametrize("text", ["", "просто текст", "15-го", "399"])
def test_parse_rejects(text):
    assert S.parse_sub_text(text) is None


def test_year_month_dropped_for_month_period():
    d = S.parse_sub_text("сервис 100 в месяц 12.03")
    assert d["anchor_month"] is None and d["anchor_day"] == 12


# ── хранилище и изоляция ──────────────────────────────────────────────

@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "t.db")
    S.init_db()
    with S._connect() as c:
        c.execute("CREATE TABLE user_settings (user_id INTEGER PRIMARY KEY, timezone TEXT)")
        c.execute("INSERT INTO user_settings VALUES (2, 'America/Argentina/Buenos_Aires')")
    return tmp_path


A, B = 1, 2
TODAY = date(2026, 10, 1)


def _sub(**kw):
    d = dict(name="Тест", amount=100, currency="RUB", period="month",
             anchor_day=15, anchor_month=None, remind_before=2)
    d.update(kw)
    return d


class TestIsolation:
    def test_other_user_cannot_see_or_touch(self, db):
        sid = S.db_add(A, _sub(), TODAY)
        assert [s["id"] for s in S.db_list(A)] == [sid]
        assert S.db_list(B) == []
        assert S.db_get(B, sid) is None
        assert S.db_update(B, sid, status="paused") is False
        assert S.db_delete(B, sid) is False
        assert S.mark_paid(B, sid, TODAY) is None
        assert S.db_get(A, sid)["status"] == "active"

    def test_update_whitelist(self, db):
        sid = S.db_add(A, _sub(), TODAY)
        assert S.db_update(A, sid, created_at="x", period="year") is False
        assert S.db_get(A, sid)["period"] == "month"

    def test_cancelled_hidden_from_list(self, db):
        sid = S.db_add(A, _sub(), TODAY)
        S.db_update(A, sid, status="cancelled")
        assert S.db_list(A) == []
        assert len(S.db_list(A, include_cancelled=True)) == 1

    def test_user_tz(self, db):
        assert S.user_tz(B).key == "America/Argentina/Buenos_Aires"
        assert S.user_tz(A).key == "Europe/Moscow"


class TestPaid:
    def test_paid_advances_and_resets(self, db):
        sid = S.db_add(A, _sub(), TODAY)
        S.db_update(A, sid, remind_state="pre:2026-10-15")
        nxt = S.mark_paid(A, sid, TODAY)
        assert nxt == date(2026, 11, 15)
        s = S.db_get(A, sid)
        assert s["next_charge"] == "2026-11-15" and s["remind_state"] == ""


# ── напоминания ──────────────────────────────────────────────────────

class TestDueAction:
    def test_pre_window(self):
        s = {"next_charge": "2026-10-03", "remind_before": 2, "remind_state": ""}
        assert S.due_action(s, TODAY) == "pre"
        assert S.due_action(dict(s, remind_state="pre:2026-10-03"), TODAY) is None

    def test_too_early(self):
        s = {"next_charge": "2026-10-05", "remind_before": 2, "remind_state": ""}
        assert S.due_action(s, TODAY) is None

    def test_day_after_pre(self):
        s = {"next_charge": "2026-10-01", "remind_before": 2, "remind_state": "pre:2026-10-01"}
        assert S.due_action(s, TODAY) == "day"
        assert S.due_action(dict(s, remind_state="day:2026-10-01"), TODAY) is None

    def test_zero_remind_before_only_day(self):
        s = {"next_charge": "2026-10-02", "remind_before": 0, "remind_state": ""}
        assert S.due_action(s, TODAY) is None


class TestCollectDue:
    def _utc(self, y, mo, d, h):
        return datetime(y, mo, d, h, 0, tzinfo=ZoneInfo("UTC"))

    def test_respects_remind_hour_in_user_tz(self, db):
        S.db_add(A, _sub(anchor_day=2), TODAY)          # Москва, UTC+3
        # 06:00 UTC = 09:00 МСК → ещё рано
        assert S.collect_due(self._utc(2026, 10, 1, 6)) == []
        # 08:00 UTC = 11:00 МСК → пора
        due = S.collect_due(self._utc(2026, 10, 1, 8))
        assert [a for _, a, _ in due] == ["pre"]

    def test_rolls_past_dates(self, db):
        sid = S.db_add(A, _sub(anchor_day=15), TODAY)   # 2026-10-15
        S.collect_due(self._utc(2026, 12, 20, 12))
        assert S.db_get(A, sid)["next_charge"] == "2027-01-15"

    def test_paused_ignored(self, db):
        sid = S.db_add(A, _sub(anchor_day=1), TODAY)    # сегодня
        S.db_update(A, sid, status="paused")
        assert S.collect_due(self._utc(2026, 10, 1, 12)) == []

    def test_dest(self):
        import subs_addon as AD
        assert AD._dest(AD.OWNER_ID) == (AD.OWNER_CHAT, AD.OWNER_THREAD)


class TestPublic:
    def test_to_public_fields(self, db):
        sid = S.db_add(A, _sub(amount=1200, period="year", anchor_day=3, anchor_month=10), TODAY)
        pub = S.to_public(S.db_get(A, sid), TODAY)
        assert pub["days_left"] == 2 and "monthly" not in pub
        assert pub["amount_label"] == "1 200 ₽" and pub["period_label"] == "в год"
        assert "uid" not in pub and "remind_state" not in pub


def test_core_has_no_bot_imports():
    import ast, pathlib
    tree = ast.parse(pathlib.Path(S.__file__).read_text(encoding="utf-8"))
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            mods.add(n.module.split(".")[0])
    assert not mods & {"telegram", "config", "groq", "net_utils", "db"}, mods


# ── «оплачено до» ─────────────────────────────────────────────────────

class TestPaidUntil:
    T = date(2026, 10, 1)

    @pytest.mark.parametrize("text,exp", [
        ("icloud 1490 в год оплачено до 12.03.2028", "2028-03-12"),
        ("vps 500 в месяц 5-го оплачен по 05.06.27", "2027-06-05"),
        ("кинопоиск 299 оплачено до 15.11", "2026-11-15"),
        ("кинопоиск 299 оплачено до 15.02", "2027-02-15"),      # без года, уже прошло → след. год
        ("яндекс плюс 3990 в год до 2028 года", "2028-10-01"),  # только год → сегодняшние д/м
        ("сервис 1000 в год 12.03 оплачено до 2029", "2029-03-12"),  # год + якорь
    ])
    def test_parse(self, text, exp):
        d = S.parse_sub_text(text, self.T)
        assert d and d["next_charge"] == exp, (text, d)
        assert "до" not in d["name"].lower() and "оплач" not in d["name"].lower(), d["name"]

    def test_names_and_amounts_kept(self):
        d = S.parse_sub_text("icloud 1490 в год оплачено до 12.03.2028", self.T)
        assert (d["name"], d["amount"], d["period"]) == ("Icloud", 1490, "year")
        assert d["anchor_day"] is None   # якорь возьмётся из даты при сохранении

    def test_past_date_ignored(self):
        assert S.parse_sub_text("x 100 оплачено до 01.01.2020", self.T)["next_charge"] is None

    def test_no_paid_until(self):
        assert S.parse_sub_text("кинопоиск 299 руб", self.T)["next_charge"] is None

    def test_db_add_uses_paid_until_and_anchor(self, db):
        d = S.parse_sub_text("icloud 1490 в год оплачено до 12.03.2028", self.T)
        sid = S.db_add(A, d, self.T)
        s = S.db_get(A, sid)
        assert s["next_charge"] == "2028-03-12"
        assert (s["anchor_day"], s["anchor_month"]) == (12, 3)
        # после оплаты — следующий год, тот же день
        assert S.mark_paid(A, sid, date(2028, 3, 12)) == date(2029, 3, 12)

    def test_no_reminder_until_window(self, db):
        S.db_add(A, S.parse_sub_text("vps 500 в месяц оплачено до 10.12.2026", self.T), self.T)
        utc = lambda y, m, d: datetime(y, m, d, 12, tzinfo=ZoneInfo("UTC"))
        assert S.collect_due(utc(2026, 10, 15)) == []
        assert S.collect_due(utc(2026, 11, 30)) == []
        assert [a for _, a, _ in S.collect_due(utc(2026, 12, 8))] == ["pre"]

    def test_year_shown_when_other_year(self):
        assert S.fmt_date(date(2028, 3, 12), self.T) == "12 мар 2028"
        assert S.fmt_date(date(2026, 11, 2), self.T) == "2 ноя"

    def test_card_says_paid_until(self):
        d = S.parse_sub_text("icloud 1490 в год оплачено до 12.03.2028", self.T)
        assert "Оплачено до: 12 мар 2028" in S.render_card(d, self.T)


# ── сводка без «в месяц» ─────────────────────────────────────────────

class TestUpcoming:
    T = date(2026, 10, 1)

    def _s(self, **kw):
        d = dict(name="X", amount=100.0, currency="RUB", period="month", anchor_day=1,
                 anchor_month=None, next_charge="2026-10-05", status="active")
        d.update(kw)
        return d

    def test_real_charges_only(self):
        subs = [
            self._s(name="Плюс", amount=399, next_charge="2026-10-15", anchor_day=15),
            self._s(name="iCloud", amount=1490, period="year", next_charge="2027-03-12",
                    anchor_day=12, anchor_month=3),          # за 30 дней не спишется
            self._s(name="Кофе", amount=300, period="week", next_charge="2026-10-02"),
            self._s(name="Пауза", amount=999, status="paused", next_charge="2026-10-03"),
        ]
        up = S.upcoming(subs, self.T)
        # кофе: 2, 9, 16, 23, 30 окт = 5×300; плюс 399; годовая не входит
        assert up["total"] == {"RUB": 399 + 1500}
        assert up["count"] == 6
        assert up["next"]["name"] == "Кофе"

    def test_currencies_separate(self):
        subs = [self._s(amount=5, currency="USD"), self._s(amount=100)]
        assert S.upcoming(subs, self.T)["total"] == {"USD": 5, "RUB": 100}

    def test_empty(self):
        up = S.upcoming([], self.T)
        assert up == {"total": {}, "count": 0, "next": None}
        assert S.fmt_totals({}) == "0 ₽"

    def test_bot_list_has_no_monthly(self):
        subs = [self._s(name="iCloud", amount=1490, period="year", next_charge="2027-03-12",
                        anchor_day=12, anchor_month=3, id=1, remind_before=2)]
        txt = S.render_list(subs, self.T)
        assert "в месяц" not in txt.replace("1 490 ₽ в год", "")
        assert "Ближайшее: <b>iCloud</b> — 1 490 ₽, 12 мар 2027" in txt
        assert "За 30 дней спишется: 0 ₽" in txt
