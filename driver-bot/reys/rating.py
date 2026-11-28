"""Рейтинг водія за місяць (власник 29.11: «здав касу — і в кінці: дивись, твій рейтинг»).

Таблицю drive_rating щоночі наповнює сам бот із даних GPS; модуль її лише читає. Водій бачить свої числа,
своє місце й найкраще значення — без імен інших. Власник бачить усіх списком. Немає таблиці чи рядка — рейтингу немає."""
import sqlite3
from datetime import date

from . import store

MONTHS = ["січень", "лютий", "березень", "квітень", "травень", "червень", "липень", "серпень", "вересень", "жовтень", "листопад", "грудень"]
FIELDS = ("days", "ppd", "vmax", "vavg", "idle", "l100", "fkm", "over110", "place_fuel", "n")


def _two_months(today):
    cur = f"{today.year:04d}-{today.month:02d}"
    y, m = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    return cur, f"{y:04d}-{m:02d}"


def _num(v):
    return v if isinstance(v, (int, float)) else None


def _one(r):
    d = {k: _num(r[k]) for k in FIELDS}
    place, n, vmax = d["place_fuel"], d["n"], d["vmax"]
    d["fuel_tone"] = "gry" if d["l100"] is None or not place else "grn" if place == 1 else "red" if n and n > 1 and place >= n else ""
    d["speed_tone"] = "" if vmax is None else "red" if vmax >= 130 else "org" if vmax >= 110 else "grn"
    return d


def view(uid, admin=False, today=None):
    """Що показати цій людині: {"month", "me", "best", "all"} або None. Поточний місяць, а якщо рядка ще немає — минулий."""
    months = _two_months(today or date.today())
    try:
        with store.db() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM drive_rating WHERE month IN (?, ?)", months)]
    except sqlite3.Error:                                          # таблиці ще немає — рейтингу не показуємо
        return None
    try:
        for month in months:
            got = [r for r in rows if r["month"] == month]
            mine = next((r for r in got if r["tg_id"] == uid), None)
            if not (mine or (admin and got)):
                continue
            have = lambda k: [r[k] for r in got if _num(r[k]) is not None]      # noqa: E731
            best = {"l100": min(have("l100"), default=None), "idle": min(have("idle"), default=None), "ppd": max(have("ppd"), default=None)}
            out = {"month": MONTHS[int(month[5:7]) - 1], "me": _one(mine) if mine else None, "best": best, "all": None}
            if admin:                                              # імена — лише власникові
                got.sort(key=lambda r: (_num(r["place_fuel"]) is None, _num(r["place_fuel"]) or 0, str(r["name"] or "")))
                out["all"] = [dict(_one(r), name=str(r["name"] or r["tg_id"])[:40]) for r in got]
            return out
    except (KeyError, ValueError, TypeError, IndexError):          # таблиця не тієї форми — краще без рейтингу, ніж з помилкою
        return None
    return None
