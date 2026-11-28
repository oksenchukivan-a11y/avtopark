"""Рейтинг водіїв (власник 29.11): окрема кнопка в «Рейсі», один спільний період для всіх і поточний місяць поруч.
Імена й числа бачать усі, хто має доступ до «Рейсу», — так вирішив власник («хай дивляться»).

Таблицю drive_rating щоночі наповнює сам бот із даних GPS; модуль її лише читає. Рядки з month='period' — спільний
період (його підпис задає REYS_RATING_LABEL), рядки 'РРРР-ММ' — місяці. Немає таблиці чи рядків — рейтингу немає."""
import os
import sqlite3
from datetime import date

from . import store

MONTHS = ["січень", "лютий", "березень", "квітень", "травень", "червень", "липень", "серпень", "вересень", "жовтень", "листопад", "грудень"]
FIELDS = ("days", "ppd", "vmax", "idle", "l100", "over110")


def _two_months(today):
    cur = f"{today.year:04d}-{today.month:02d}"
    y, m = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    return cur, f"{y:04d}-{m:02d}"


def _num(v):
    return v if isinstance(v, (int, float)) else None


def view(uid, today=None):
    """{"periods": [{"label", "rows": [{name, me, days, ppd, vmax, idle, l100, over110}]}]} або None.
    Спершу спільний період, потім поточний місяць (а якщо його ще немає — минулий)."""
    cur, prev = _two_months(today or date.today())
    try:
        with store.db() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM drive_rating WHERE month IN ('period', ?, ?)", (cur, prev))]
        periods = []
        for key in ("period", cur, prev):
            got = [r for r in rows if r["month"] == key]
            if not got or (key == prev and any(r["month"] == cur for r in rows)):
                continue
            label = (os.environ.get("REYS_RATING_LABEL", "").strip()[:30] or "за період") if key == "period" else MONTHS[int(key[5:7]) - 1]
            got.sort(key=lambda r: str(r["name"] or ""))
            periods.append({"label": label, "rows": [dict({k: _num(r[k]) for k in FIELDS}, name=str(r["name"] or "?")[:40],
                                                         me=r["tg_id"] == uid) for r in got]})
        return {"periods": periods} if periods else None
    except (sqlite3.Error, KeyError, ValueError, TypeError, IndexError):   # таблиці немає або вона іншої форми — без рейтингу, але без помилки
        return None
