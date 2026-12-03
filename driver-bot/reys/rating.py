"""Рейтинг водіїв (власник 29.11): окрема кнопка в «Рейсі», один спільний період для всіх і поточний місяць поруч.
Імена й числа бачать усі, хто має доступ до «Рейсу», — так вирішив власник («хай дивляться»).

Числа беруться з двох місць і зводяться по людині:
- з GPS — таблиця drive_rating, яку щоночі наповнює сам бот (модуль її лише читає): рядки month='period' — спільний
  період (підпис — REYS_RATING_LABEL), 'РРРР-ММ' — місяці. Пальне, швидкість, холостий хід; коли бот їх порахує —
  ще stop_min (хвилин на одній точці) та extra_km (зайві кілометри);
- із самого «Рейсу» — те, що екіпаж відмітив у справжніх рейсах: повернення, побитий товар, чи здано касу в день рейсу.
  Екіпаж із двох отримує ці числа порівну: рейс у них спільний. Початок спільного періоду — REYS_RATING_FROM (РРРР-ММ-ДД).
Немає ні таблиці, ні рейсів — рейтингу немає."""
import json
import os
import re
import sqlite3
from datetime import date

from . import clock, store

MONTHS = ["січень", "лютий", "березень", "квітень", "травень", "червень", "липень", "серпень", "вересень", "жовтень", "листопад", "грудень"]
GPS = ("days", "ppd", "vmax", "idle", "l100", "over110", "stop_min", "extra_km")
OWN = ("runs", "ontime", "back", "back100", "dmg", "dmg_sum")


def _two_months(today):
    cur = f"{today.year:04d}-{today.month:02d}"
    y, m = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
    return cur, f"{y:04d}-{m:02d}"


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _from_gps(months):
    """{місяць: {tg_id: рядок}} з таблиці бота. Таблиці немає або вона іншої форми — порожньо."""
    try:
        with store.db() as c:
            rows = [dict(r) for r in c.execute(f"SELECT * FROM drive_rating WHERE month IN ({','.join('?' * len(months))})", months)]
        out = {}
        for r in rows:
            out.setdefault(r["month"], {})[int(r["tg_id"])] = dict({k: _num(r.get(k)) for k in GPS}, name=str(r.get("name") or "")[:40])
        return out
    except (sqlite3.Error, KeyError, ValueError, TypeError):
        return {}


def _from_runs(first, last):
    """{tg_id: {...}} із справжніх зданих рейсів за дні від first до last включно (навчальні й пробні не рахуються)."""
    try:
        with store.db() as c:
            rows = c.execute("SELECT d.tg_id, d.day, d.closed_at, r.data FROM reys_daily d JOIN reys_runs r ON r.id = d.run_id "
                             "WHERE COALESCE(d.test, 0) = 0 AND d.day >= ? AND d.day <= ?", (first, last)).fetchall()
    except sqlite3.Error:
        return {}
    acc = {}
    for r in rows:
        try:
            stops = json.loads(r["data"]).get("stops") or []
        except (ValueError, TypeError, AttributeError):
            continue
        a = acc.setdefault(int(r["tg_id"]), {"runs": 0, "ok": 0, "points": 0, "back": 0, "dmg": 0, "dmg_sum": 0.0})
        a["runs"] += 1
        a["ok"] += 1 if str(r["closed_at"] or "")[:10] == str(r["day"] or "") else 0      # касу й звіт здано того ж дня
        for s in stops:
            st, probs = s.get("status") or {}, s.get("probs") or []
            a["points"] += 1 if st else 0
            a["back"] += (1 if st.get("kind") == "back" else 0) + sum(1 for p in probs if p.get("kind") == "refuse")
            a["dmg"] += sum(1 for p in probs if p.get("kind") == "dmg")
            a["dmg_sum"] += sum(p.get("cut") or 0 for p in probs if p.get("kind") == "dmg")
    return {t: {"runs": a["runs"], "ontime": round(100 * a["ok"] / a["runs"]), "back": a["back"],
                "back100": round(100 * a["back"] / a["points"], 1) if a["points"] else None,
                "dmg": a["dmg"], "dmg_sum": round(a["dmg_sum"], 2)} for t, a in acc.items() if a["runs"]}


def enabled() -> bool:
    """Власник 29.11: рейтинг ще допрацьовується, водіям його не показуємо. Вмикається окремо — REYS_RATING=1."""
    return os.environ.get("REYS_RATING") == "1"


def view(uid, today=None):
    """{"periods": [{"label", "rows": [{name, me, …числа…}]}]} або None. Спершу спільний період, потім поточний місяць
    (а якщо за нього ще нічого немає — минулий). Поки рейтинг не ввімкнено — None: кнопки в меню немає."""
    if not enabled():
        return None
    today = today or clock.today()
    cur, prev = _two_months(today)
    gps = _from_gps(("period", cur, prev))
    start = os.environ.get("REYS_RATING_FROM", "").strip()
    start = start if re.fullmatch(r"\d{4}-\d{2}-\d{2}", start) else "0000-00-00"
    own = {"period": _from_runs(start, "9999-12-31"), cur: _from_runs(cur + "-01", cur + "-31"), prev: _from_runs(prev + "-01", prev + "-31")}
    names = store.known_people()
    periods = []
    for key in ("period", cur, prev):
        g, o = gps.get(key, {}), own.get(key, {})
        if not (g or o) or (key == prev and (gps.get(cur) or own.get(cur))):
            continue
        label = (os.environ.get("REYS_RATING_LABEL", "").strip()[:30] or "за період") if key == "period" else MONTHS[int(key[5:7]) - 1]
        rows = []
        for t in sorted(set(g) | set(o)):
            row = {k: None for k in GPS + OWN}
            row.update({k: v for k, v in g.get(t, {}).items() if k in GPS})
            row.update(o.get(t, {}))
            rows.append(dict(row, name=(g.get(t, {}).get("name") or names.get(t) or "?")[:40], me=t == uid))
        rows.sort(key=lambda r: r["name"])
        periods.append({"label": label, "rows": rows})
    return {"periods": periods} if periods else None
