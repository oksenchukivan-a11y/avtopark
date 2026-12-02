"""«Звіт за день» усередині рейсу (рішення власника 27.11): те, що водій щовечора вводив окремою анкетою,
збирається під час здачі каси. Авто вибирає на старті; ящики, пошту й стан авто — перед здачею;
точки, штуки й кілометри рахуються самі. Екіпаж із двох ділить ящики, точки й штуки навпіл.

Поки йде звірка зі старим звітом, усе пишеться в окрему таблицю reys_daily і зарплату не зачіпає.
У таблицю старого звіту рядок піде лише з прапорцем REYS_TO_REPORTS=1 — функцією, яку дає сам бот."""
import asyncio
import inspect
import json
import logging
import os
import re
from datetime import datetime

from . import engine, onec, store

log = logging.getLogger("reys")
VEHICLES: dict = {}          # {код авто: назва або вигляд} — дає бот у setup(); без цього звіту за день у рейсі немає
KM_FOR = None                # функція бота: (коди авто, день) → (км, деталі) або None
TO_REPORTS = None            # функція бота: (рядок-словник) — запис у таблицю старого звіту
ON_PHOTO = None              # функція бота: (bot, tg_id, file_id, авто, опис) — фото пошкодження
PARCELS = None               # функція бота: (день) → [{supplier, ttn, places}] — посилки, які мають прийти поштою
TASKS: set = set()
REAL = "Document_РеализацияТоваровУслуг"
FIELDS = ("run_id", "tg_id", "day", "sheet_ref", "route", "vehicle", "boxes", "points", "pieces", "boxes_received",
          "boxes_sent", "vehicle_ok", "damage_vehicle", "damage_desc", "damage_photo", "hours_fact", "km", "km_detail",
          "share", "km_owner", "full_boxes", "full_points", "full_pieces", "started_at", "closed_at", "test", "src",
          "sent", "sent_mode", "vehicle_log", "ts", "own")


def enabled() -> bool:
    return bool(VEHICLES) and os.environ.get("REYS_DAILY", "1") != "0"


def init():
    with store.db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS reys_daily(
            run_id INTEGER NOT NULL, tg_id INTEGER NOT NULL, day TEXT, sheet_ref TEXT, route TEXT, vehicle TEXT,
            boxes REAL, points REAL, pieces REAL, boxes_received REAL, boxes_sent REAL DEFAULT 0,
            vehicle_ok INTEGER, damage_vehicle TEXT, damage_desc TEXT, damage_photo TEXT,
            hours_fact REAL, km REAL, km_detail TEXT, share REAL, km_owner INTEGER,
            full_boxes REAL, full_points REAL, full_pieces REAL, started_at TEXT, closed_at TEXT,
            test INTEGER DEFAULT 0, src TEXT DEFAULT 'reys', sent INTEGER DEFAULT 0, sent_mode TEXT, vehicle_log TEXT, ts TEXT,
            own INTEGER DEFAULT 0, UNIQUE(run_id, tg_id));
        CREATE TABLE IF NOT EXISTS reys_photo_wait(tg_id INTEGER PRIMARY KEY, run_id INTEGER, ts TEXT);
        """)
        have = {r["name"] for r in c.execute("PRAGMA table_info(reys_daily)")}
        for col in ("sent_mode", "vehicle_log"):
            if col not in have:
                c.execute(f"ALTER TABLE reys_daily ADD COLUMN {col} TEXT")
        if "own" not in have:        # чиї числа в рядку: 1 — сам здавав касу, 2 — здав свій звіт окремо, 0 — частка зі звіту напарника
            c.execute("ALTER TABLE reys_daily ADD COLUMN own INTEGER DEFAULT 0")


def look(code, raw):
    """Авто для екрана вибору: назва, тип кузова, колір, чи електричка. Бот дає назву або словник
    {name, kind: van|small, color: '#rrggbb', ev: True}; чого немає — вгадуємо з назви."""
    d = raw if isinstance(raw, dict) else {"name": raw}
    name = str(d.get("name") or code)
    low = name.casefold()
    kind = d.get("kind") if d.get("kind") in ("van", "small") else ("small" if any(x in low for x in ("kangoo", "caddy", "berlingo", "partner", "leaf")) else "van")
    color = str(d.get("color") or "")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        color = "#e3e6e8"
    ev = bool(d.get("ev")) if "ev" in d else any(x in low for x in ("z.e", "електро", "electric", "leaf"))
    return {"code": str(code), "name": name, "kind": kind, "color": color, "ev": ev, "img": picture(d, low, color, ev)}


IMG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "img")


def picture(d, low, color, ev) -> str:
    """Мальована картинка авто (власник 28.11: «предмети хай малює GPT»): назва файла з теки img без розширення.
    Бот може назвати її сам ({"img": "master-green"}) або вимкнути ({"img": ""}); інакше добираємо за моделлю й кольором.
    Немає картинки — застосунок малює просту машинку свого кольору, як раніше."""
    if "img" in d:
        name = str(d.get("img") or "")
    elif "master" in low:
        r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
        name = "master-green" if g > r + 20 and g > b + 20 else "master-white"
    elif "kangoo" in low:
        name = "kangoo-ze" if ev else "kangoo-brown"
    else:
        name = ""
    return name if re.fullmatch(r"[a-z0-9-]{1,40}", name) and os.path.isfile(os.path.join(IMG_DIR, name + ".webp")) else ""


def set_fleet(vehicles):
    """Парк із setup(): зберігаємо вже з виглядом. Порядок — як дав бот."""
    VEHICLES.clear()
    for k, v in (vehicles or {}).items():
        VEHICLES[str(k)] = look(k, v)


def car_name(code) -> str:
    v = VEHICLES.get(code)
    return (v["name"] if isinstance(v, dict) else str(v)) if v else str(code or "")


def vehicles_view():
    return [look(k, v) for k, v in VEHICLES.items()]


def set_vehicles(run, codes):
    """Авто рейсу: усі, на яких їздив за день, у порядку вибору (пересів — додав). Міняти можна будь-коли до здачі каси.
    Повертає список або кидає ValueError з текстом для водія."""
    if not isinstance(codes, list):
        raise ValueError("Вибери авто")
    picked = [c for c in codes if isinstance(c, str) and c in VEHICLES]
    if not picked or len(picked) != len(codes) or len(set(picked)) != len(picked):   # чуже авто чи те саме двічі
        raise ValueError("Вибери авто зі списку")
    if len(picked) > 4:
        raise ValueError("Забагато авто на один день")
    run["vehicles"] = picked
    return picked


def set_post(run, sent, received):
    """Пошта за день: скільки ящиків відправив і скільки отримав. Вводиться будь-коли в рейсі, останнє число — чинне."""
    run["post"] = {"sent": _count(sent or 0, "Відправив", 3000), "received": _count(received or 0, "Отримав", 3000)}
    return run["post"]


async def expected(day):
    """Посилки, які сьогодні мають прийти (з бланків замовлень постачальникам) — якщо бот уміє їх дати."""
    if not PARCELS:
        return []
    try:
        got = await asyncio.wait_for(_call(PARCELS, day), 6)
        return [{"supplier": str(p.get("supplier", ""))[:60], "ttn": str(p.get("ttn", ""))[:30],
                 "places": int(p.get("places") or 0)} for p in (got or []) if isinstance(p, dict)][:30]
    except Exception as e:                                         # джерело мовчить — пошта вводиться як завжди
        log.warning("reys: очікувані посилки не взято: %s", e)
        return []


def _count(v, name, top):
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{name}: потрібне число") from None
    if not 0 <= n <= top:
        raise ValueError(f"{name}: число від 0 до {top}")
    return n


def check(run, d):
    """Перевіряє «Звіт за день» перед здачею каси. Повертає чистий словник або кидає ValueError з текстом для водія."""
    cars = run.get("vehicles") or []
    if not cars:
        raise ValueError("Спершу вибери авто")
    if not isinstance(d, dict) or d.get("boxes") in (None, ""):
        raise ValueError("Скільки ящиків розвіз?")
    was = run.get("post") or {}                                    # пошту могли ввести ще в дорозі — на закритті підтверджують
    pick = lambda k: d.get(k) if d.get(k) not in (None, "") else was.get(k, 0)      # noqa: E731
    out = {"boxes": _count(d.get("boxes"), "Ящики", 3000), "sent": _count(pick("sent"), "Відправив", 3000),
           "received": _count(pick("received"), "Отримав", 3000)}
    if d.get("ok") is True:
        return dict(out, ok=True, damage_vehicle="", damage_desc="")
    if d.get("ok") is not False:
        raise ValueError("Авто в порядку чи є пошкодження?")
    desc = " ".join(str(d.get("desc") or "").split())[:500]
    car = d.get("car") if d.get("car") in cars else (cars[0] if len(cars) == 1 else "")
    if not car:
        raise ValueError("Яке авто пошкоджено?")
    if len(desc) < 3:
        raise ValueError("Опиши пошкодження кількома словами")
    return dict(out, ok=False, damage_vehicle=car, damage_desc=desc)


def reported(tg_id, day) -> bool:
    """Чи здано сьогодні повний «Звіт за день» (у будь-якому рейсі цієї людини чи її екіпажу)."""
    with store.db() as c:
        return bool(c.execute("SELECT 1 FROM reys_daily WHERE tg_id=? AND day=? AND COALESCE(test, 0)=0 AND src='reys' LIMIT 1",
                              (tg_id, str(day or ""))).fetchone())


def need(tg_id, run, trial=False) -> str:
    """Звіт за день — один на день на водія, а не в кожному рейсі (два склади — два рейси). Відповідь для здачі каси:
    'ask' — питаємо зараз; 'later' — у людини ще відкритий рейс іншої фірми, спитаємо там; 'done' — сьогодні вже здано.
    Навчальний і пробний рейс анкету показує завжди — на ній вчаться."""
    if run.get("demo") or run.get("snap") or trial:
        return "ask"
    if reported(tg_id, run.get("day")):
        return "done"
    return "later" if store.other_open(tg_id) else "ask"


def light(run, d=None, add=False):
    """Рейс, у якому повний звіт за день не питали. 'later' — у рядок ідуть лише авто й пошта цього рейсу, ящики водій
    назве у повному звіті дня. 'done' (add) — звіт дня вже здано раніше, тож питаємо тільки ящики цього рейсу:
    за ящики платять, губити їх не можна. Кидає ValueError з текстом для водія."""
    post = run.get("post") or {}
    boxes = 0
    if add:
        if not isinstance(d, dict) or d.get("boxes") in (None, ""):
            raise ValueError("Скільки ящиків у цьому рейсі?")
        boxes = _count(d.get("boxes"), "Ящики", 3000)
    return {"boxes": boxes, "sent": post.get("sent", 0), "received": post.get("received", 0), "ok": True,
            "damage_vehicle": "", "damage_desc": "", "part": "add" if add else "later"}


def cars_today(tg_id, day):
    """Авто, які людина сьогодні вже назвала в іншому рейсі, — щоб у другому маршруті не питати вдруге."""
    for _, other in store.other_open(tg_id):
        cars = [c for c in other.get("vehicles") or [] if c in VEHICLES]
        if cars:
            return cars
    with store.db() as c:
        r = c.execute("SELECT vehicle FROM reys_daily WHERE tg_id=? AND day=? AND COALESCE(test, 0)=0 AND vehicle<>'' "
                      "ORDER BY closed_at DESC LIMIT 1", (tg_id, str(day or ""))).fetchone()
    return [c for c in (r["vehicle"].split(",") if r else []) if c in VEHICLES]


def write(run_id, run, team, test, by=None):
    """Рядок на кожного з екіпажу. Швидко й без мережі — штуки та кілометри дописуються слідом (enrich).
    by — хто здавав касу: це його числа; напарник може здати свій звіт окремо до кінця дня (own_report)."""
    d, share = run["daily"], round(1 / len(team), 4)
    started, closed = store.run_times(run_id)
    try:
        hours = round((datetime.fromisoformat(closed) - datetime.fromisoformat(started)).total_seconds() / 3600, 1)
    except (TypeError, ValueError):
        hours = None
    points = sum(1 for s in run["stops"] if s.get("status"))       # усі точки з відміткою, і борги поруч теж
    route = "Навчальний рейс" if run.get("demo") else (run.get("title") or f"Путівка {run.get('sheet_no', '')}".strip())
    rows = []
    for n, t in enumerate(team):
        rows.append(dict(
            run_id=run_id, tg_id=t, day=run.get("day", ""), sheet_ref=run.get("sheet_ref", ""), route=route,
            vehicle=",".join(run.get("vehicles") or []), boxes=round(d["boxes"] * share, 2),
            points=round(points * share, 2), pieces=None, boxes_received=round(d["received"] * share, 2),
            boxes_sent=round(d["sent"] * share, 2),
            vehicle_ok=None if d.get("part") else (1 if d["ok"] else 0), damage_vehicle=d["damage_vehicle"], damage_desc=d["damage_desc"],
            damage_photo=None, hours_fact=hours, km=None, km_detail=None, share=share, km_owner=1 if n == 0 else 0,
            full_boxes=d["boxes"], full_points=points, full_pieces=None, started_at=started, closed_at=closed,
            test=1 if test else 0, src={"add": "reys-add", "later": "reys-part"}.get(d.get("part"), "reys"), sent=0, sent_mode=None,
            vehicle_log=json.dumps(run.get("vehicle_log") or [], ensure_ascii=False), ts=store.now(),
            own=1 if t == by else 0))
    with store.db() as c:
        c.executemany(f"INSERT OR REPLACE INTO reys_daily({', '.join(FIELDS)}) VALUES({', '.join('?' * len(FIELDS))})",
                      [tuple(r[f] for f in FIELDS) for r in rows])
    return rows


def rows(day=None, run_id=None, with_test=False):
    """Рядки звіту: за день (для вечірньої звірки зі старим звітом) або за рейс.
    За день — лише справжні рейси: навчальні й пробні (test=1) у зведення не йдуть; with_test=True — показати й їх."""
    with store.db() as c:
        if run_id is not None:
            got = c.execute("SELECT * FROM reys_daily WHERE run_id=? ORDER BY km_owner DESC, tg_id", (run_id,))
        else:
            got = c.execute("SELECT * FROM reys_daily WHERE day=? AND (? OR COALESCE(test, 0)=0) ORDER BY run_id, km_owner DESC",
                            (str(day), 1 if with_test else 0))
        return [dict(r) for r in got]


async def pieces(run):
    """Скільки штук товару доставлено: кількість із накладних, що їхали й лишились у клієнта,
    мінус те, чого не вистачило або від чого клієнт відмовився. None — 1С не відповіла."""
    refs, minus = set(), 0.0
    for s in run["stops"]:
        st = s.get("status")
        if not st or st.get("kind") == "back" or s["key"].startswith("demo"):
            continue
        refs |= {i["ref"] for i in engine.riding(s)}
        minus += sum(p.get("qty") or 0 for p in s.get("probs", []) if p["kind"] in ("miss", "refuse"))
    if not refs or not onec.configured():
        return None
    docs = await onec.by_keys(REAL, refs, "Ref_Key,Товары", n=8)   # накладні з рядками важкі: по 30 1С обрізає відповідь
    total = sum(x.get("Количество") or 0 for d in docs for x in d.get("Товары") or [])
    return max(0.0, round(total - minus, 2))


async def _call(fn, *a):
    out = fn(*a)
    return await out if inspect.isawaitable(out) else out


async def enrich(run_id, run):
    """Після здачі каси, вже без водія: штуки з 1С, кілометри з GPS, і — якщо ввімкнено — запис у старий звіт."""
    try:
        n = await pieces(run)
    except Exception as e:                                         # 1С мовчить — звіт лишається без штук
        log.warning("reys: штуки з 1С не взято: %s", e)
        n = None
    km = None
    if KM_FOR and run.get("vehicles") and not (run.get("daily") or {}).get("part"):     # пробіг дня — один раз, у повному звіті
        try:
            km = await _call(KM_FOR, list(run["vehicles"]), run.get("day", ""))
        except Exception as e:
            log.warning("reys: кілометри не взято: %s", e)
    with store.db() as c:
        if n is not None:
            c.execute("UPDATE reys_daily SET full_pieces=?, pieces=ROUND(? * share, 2) WHERE run_id=?", (n, n, run_id))
        if km:
            detail = km[1] if isinstance(km[1], str) else json.dumps(km[1], ensure_ascii=False)
            c.execute("UPDATE reys_daily SET km=?, km_detail=? WHERE run_id=?", (km[0], detail, run_id))
    await push(run_id)


async def push(run_id, amend=None, only=None):
    """Запис у старий звіт (лише з REYS_TO_REPORTS=1). amend — що змінилось після здачі каси (зараз тільки 'post'):
    тоді вже надісланий рядок іде ще раз із позначкою amend, і бот має замінити ним попередній, а не додати."""
    if os.environ.get("REYS_TO_REPORTS") != "1" or not TO_REPORTS:
        return
    for r in rows(run_id=run_id):
        if only and r["tg_id"] != only:                            # свій звіт напарника: іде лише його рядок
            continue
        if r["test"] or (r["sent"] and not amend):
            continue                                               # навчальні й пробні рейси в зарплату не йдуть ніколи
        try:
            # бот відповідає: 'written' — записав у старий звіт; 'checked' — водій уже заповнив його сам, лише звірено;
            # нічого — не надіслано, рядок лишається з sent=0
            how = await _call(TO_REPORTS, dict(r, amend=amend) if r["sent"] and amend else dict(r))
            if how:
                with store.db() as c:
                    c.execute("UPDATE reys_daily SET sent=1, sent_mode=? WHERE run_id=? AND tg_id=?",
                              (str(how)[:20], run_id, r["tg_id"]))
            else:
                log.warning("reys: старий звіт рядок не прийняв (рейс %s, водій %s)", run_id, r["tg_id"])
        except Exception:
            log.exception("reys: рядок звіту за день не записано (рейс %s, водій %s)", run_id, r["tg_id"])


def late(tg_id, day=None):
    """Останній справжній рейс, по якому ця людина сьогодні вже здала касу. Власник 28.11: з маршруту вертаються
    о другій-третій, здають касу, а потім ще їдуть на пошту — тож пошту дня можна дописати й після здачі, до кінця дня.
    Власник 29.11: навчальні й пробні рейси сюди не потрапляють, і рядок один — пошта рахується за день, а не за рейс."""
    day = str(day or datetime.now().date())
    with store.db() as c:
        got = c.execute("SELECT run_id, route, share, boxes_sent, boxes_received FROM reys_daily WHERE tg_id=? "
                        "AND substr(closed_at, 1, 10)=? AND COALESCE(test, 0)=0 ORDER BY closed_at DESC, run_id DESC LIMIT 1",
                        (tg_id, day)).fetchall()
    full = lambda r, k: int(round((r[k] or 0) / (r["share"] or 1)))       # noqa: E731 — у рядку лежить частка водія
    return [{"run": r["run_id"], "title": r["route"] or "", "sent": full(r, "boxes_sent"),
             "received": full(r, "boxes_received")} for r in got]


def amend_post(run_id, sent, received, by=None):
    """Пошта після здачі каси: нові числа за рейс, кожному з екіпажу — його частка. Повертає (було, стало).
    Хто здав свій звіт окремо (own=2), у того пошта своя: він міняє лише свій рядок, а чужий допис його рядка не чіпає."""
    now = {"sent": _count(sent or 0, "Відправив", 3000), "received": _count(received or 0, "Отримав", 3000)}
    run = store.closed(run_id)
    with store.db() as c:
        mine = c.execute("SELECT own, share, boxes_sent, boxes_received FROM reys_daily WHERE run_id=? AND tg_id=?",
                         (run_id, by)).fetchone() if by else None
    if mine and mine["own"] == 2:
        full = lambda k: int(round((mine[k] or 0) / (mine["share"] or 1)))      # noqa: E731
        was = {"sent": full("boxes_sent"), "received": full("boxes_received")}
        if run and isinstance((run.get("daily_own") or {}).get(str(by)), dict):
            run["daily_own"][str(by)].update(now)
            store.amend(run_id, run)
        with store.db() as c:
            c.execute("UPDATE reys_daily SET boxes_sent=ROUND(? * share, 2), boxes_received=ROUND(? * share, 2), ts=? "
                      "WHERE run_id=? AND tg_id=?", (now["sent"], now["received"], store.now(), run_id, by))
        return was, now
    was = {}
    if run:                                                        # у самому рейсі теж — щоб підсумки не розходились
        was = {k: (run.get("daily") or {}).get(k, 0) for k in ("sent", "received")}
        run["post"] = dict(now)
        if run.get("daily"):
            run["daily"].update(now)
        store.amend(run_id, run)
    with store.db() as c:
        c.execute("UPDATE reys_daily SET boxes_sent=ROUND(? * share, 2), boxes_received=ROUND(? * share, 2), ts=? "
                  "WHERE run_id=? AND COALESCE(own, 0)<>2", (now["sent"], now["received"], store.now(), run_id))
    return was, now


def owed(tg_id, day=None):
    """Рейси, де касу сьогодні здав напарник, а ця людина свого звіту за день ще не здала. Власник 02.12: «коли один
    водій закрив маршрут, у іншого теж закрився, і він не може здати звіт за день» — тож другий здає свій до кінця дня.
    Гроші тут ні до чого: каса здана один раз. Навчальних і пробних рейсів тут немає.
    mode: 'ask' — повний звіт (ящики, пошта, авто); 'add' — свій звіт дня вже є, тут лише ящики цього рейсу."""
    day = str(day or datetime.now().date())
    with store.db() as c:
        got = c.execute(
            "SELECT d.run_id, d.route, d.day, d.share, d.src, d.vehicle, d.boxes_sent, d.boxes_received, "
            "(SELECT tg_id FROM reys_daily x WHERE x.run_id=d.run_id AND x.own=1 LIMIT 1) AS by_row, "
            "(SELECT tg_id FROM reys_events e WHERE e.run_id=d.run_id AND e.action='close' ORDER BY e.id DESC LIMIT 1) AS by_log "
            "FROM reys_daily d WHERE d.tg_id=? AND substr(d.closed_at, 1, 10)=? AND COALESCE(d.test, 0)=0 "
            "AND COALESCE(d.own, 0)=0 AND d.share<1 ORDER BY d.closed_at, d.run_id", (tg_id, day)).fetchall()
        mine = {r["day"] for r in c.execute("SELECT day FROM reys_daily WHERE tg_id=? AND COALESCE(test, 0)=0 "
                                            "AND src='reys' AND own IN (1, 2)", (tg_id,))}
    out, busy = [], None
    for r in got:
        by = r["by_row"] or r["by_log"]
        if by == tg_id:                                            # сам і здавав (рядки, записані до цієї колонки)
            continue
        mode = "add" if r["day"] in mine or any(x["mode"] == "ask" and x["day"] == r["day"] for x in out) else "ask"
        if r["src"] == "reys-part" and mode == "ask":             # повний звіт дня відкладено на другий маршрут:
            busy = store.other_open(tg_id) if busy is None else busy      # якщо людина й сама в ньому — спитають там
            if busy:
                continue
        full = lambda k: int(round((r[k] or 0) / (r["share"] or 1)))      # noqa: E731
        out.append({"run": r["run_id"], "title": r["route"] or "", "mode": mode, "by": by, "day": r["day"],
                    "cars": [x for x in (r["vehicle"] or "").split(",") if x],
                    "sent": full("boxes_sent"), "received": full("boxes_received")})
    return out


def own_report(run_id, tg_id, d):
    """Свій звіт за день від того, хто касу не здавав. Міняє лише його рядок: частка та сама (у парі — навпіл),
    числа — його. Каса, рядок напарника й підсумок рейсу лишаються як були. Повертає (що записано, рейс, режим).
    Кидає ValueError з текстом для водія."""
    todo = next((x for x in owed(tg_id) if x["run"] == run_id), None)
    run = store.closed(run_id)
    if not todo or not run:
        raise ValueError("Свій звіт можна здати тільки в день рейсу")
    if todo["mode"] == "ask":
        got = check(run, d)
    else:
        if not isinstance(d, dict) or d.get("boxes") in (None, ""):
            raise ValueError("Скільки ящиків у цьому рейсі?")
        got = {"boxes": _count(d.get("boxes"), "Ящики", 3000)}
    with store.db() as c:
        if todo["mode"] == "ask":
            c.execute("UPDATE reys_daily SET boxes=ROUND(? * share, 2), full_boxes=?, boxes_sent=ROUND(? * share, 2), "
                      "boxes_received=ROUND(? * share, 2), vehicle_ok=?, damage_vehicle=?, damage_desc=?, src='reys', "
                      "own=2, ts=? WHERE run_id=? AND tg_id=?",
                      (got["boxes"], got["boxes"], got["sent"], got["received"], 1 if got["ok"] else 0,
                       got["damage_vehicle"], got["damage_desc"], store.now(), run_id, tg_id))
        else:
            c.execute("UPDATE reys_daily SET boxes=ROUND(? * share, 2), full_boxes=?, own=2, ts=? WHERE run_id=? AND tg_id=?",
                      (got["boxes"], got["boxes"], store.now(), run_id, tg_id))
    run.setdefault("daily_own", {})[str(tg_id)] = dict(got)
    store.amend(run_id, run)
    return got, run, todo["mode"]


def start_push(run_id, amend, only=None):
    task = asyncio.get_running_loop().create_task(push(run_id, amend, only))
    TASKS.add(task)
    task.add_done_callback(TASKS.discard)
    return task


def start_enrich(run_id, run):
    task = asyncio.get_running_loop().create_task(enrich(run_id, run))
    TASKS.add(task)
    task.add_done_callback(TASKS.discard)
    return task


async def drain():
    """Дочекатись фонових дописів (для перевірок)."""
    while TASKS:
        await asyncio.gather(*list(TASKS), return_exceptions=True)


# ---------- фото пошкодження ----------

def wait_photo(tg_id, run_id):
    with store.db() as c:
        c.execute("INSERT OR REPLACE INTO reys_photo_wait(tg_id, run_id, ts) VALUES(?,?,?)", (tg_id, run_id, store.now()))


def photo_wait(tg_id, max_hours=12):
    """Рейс, для якого від цієї людини чекаємо фото пошкодження (None — не чекаємо)."""
    with store.db() as c:
        r = c.execute("SELECT run_id, ts FROM reys_photo_wait WHERE tg_id=?", (tg_id,)).fetchone()
    if not r or (datetime.now() - datetime.fromisoformat(r["ts"])).total_seconds() > max_hours * 3600:
        return None
    return r["run_id"]


def set_photo(tg_id, run_id, file_id):
    with store.db() as c:
        c.execute("UPDATE reys_daily SET damage_photo=? WHERE run_id=?", (file_id, run_id))
        c.execute("DELETE FROM reys_photo_wait WHERE tg_id=? OR run_id=?", (tg_id, run_id))
