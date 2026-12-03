"""«Звіт за день» у рейсі. Власник 02.12: звіт відв'язано від каси — це окрема кнопка, яка працює до кінця дня.
Власник 03.12: точки, ящики, штуки й гроші рахуються самі — тому, хто відмітив точку (ящики він ставить на самій
точці); у звіті людина вписує лише пошту (відправив, отримав) і стан авто. Дописувати можна. Авто — на старті;
кілометри рахуються самі.

Відповіді людини за день лежать у reys_day. У reys_daily — рядок на кожну людину й рейс (пишеться, коли вона здає
свою касу): ящики, точки й гроші — у рядку свого рейсу; пошта, стан авто й пробіг дня — на останньому за день рядку.

Поки йде звірка зі старим звітом, зарплату це не зачіпає. У таблицю старого звіту рядок піде лише з прапорцем
REYS_TO_REPORTS=1 — функцією, яку дає сам бот."""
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
          "sent", "sent_mode", "vehicle_log", "ts", "cash", "cash_due", "debt_cash", "debt_due")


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
            sent_sig TEXT, cash REAL, cash_due REAL, debt_cash REAL, debt_due REAL, UNIQUE(run_id, tg_id));
        CREATE TABLE IF NOT EXISTS reys_day(
            tg_id INTEGER NOT NULL, day TEXT NOT NULL, boxes INTEGER, sent INTEGER, received INTEGER, ok INTEGER,
            damage_vehicle TEXT, damage_desc TEXT, damage_photo TEXT, test INTEGER DEFAULT 0, ts TEXT,
            PRIMARY KEY(tg_id, day));
        CREATE TABLE IF NOT EXISTS reys_photo_wait(tg_id INTEGER PRIMARY KEY, run_id INTEGER, ts TEXT);
        """)
        have = {r["name"] for r in c.execute("PRAGMA table_info(reys_daily)")}
        for col in ("sent_mode", "vehicle_log"):
            if col not in have:
                c.execute(f"ALTER TABLE reys_daily ADD COLUMN {col} TEXT")
        for col in ("cash", "cash_due", "debt_cash", "debt_due"):     # рахунок водієві: зібрав грошей, з них боргів, і скільки треба було
            if col not in have:
                c.execute(f"ALTER TABLE reys_daily ADD COLUMN {col} REAL")
        if "sent_sig" not in have:   # що саме пішло у старий звіт востаннє: рядок змінився — іде ще раз, із позначкою amend
            c.execute("ALTER TABLE reys_daily ADD COLUMN sent_sig TEXT")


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


def today() -> str:
    return str(datetime.now().date())


def cars_today(tg_id, day=None, real=False):
    """Авто, на яких людина сьогодні їздить: з відкритих рейсів (усіх фірм) і з рейсів, де касу вже здано.
    real — лише справжні рейси (щоб авто з навчального не перейшло у справжній)."""
    out = []
    for f in onec.FIRMS:
        with onec.use(f):
            _, run = store.open_run(tg_id)
        if run and not (real and (run.get("demo") or run.get("snap"))):
            out += run.get("vehicles") or []
    with store.db() as c:
        for r in c.execute("SELECT vehicle FROM reys_daily WHERE tg_id=? AND substr(closed_at, 1, 10)=? AND vehicle<>'' "
                           "AND (?=0 OR COALESCE(test, 0)=0) ORDER BY closed_at", (tg_id, str(day or today()), 1 if real else 0)):
            out += r["vehicle"].split(",")
    return [c for c in dict.fromkeys(out) if c in VEHICLES]


def day_get(tg_id, day=None):
    with store.db() as c:
        r = c.execute("SELECT * FROM reys_day WHERE tg_id=? AND day=?", (tg_id, str(day or today()))).fetchone()
    return dict(r) if r else None


def mates_today(tg_id, day=None):
    """З ким людина сьогодні їхала одним рейсом (за рейсами, де хтось уже здав касу)."""
    with store.db() as c:
        return sorted({r["tg_id"] for r in c.execute(
            "SELECT DISTINCT o.tg_id FROM reys_daily m JOIN reys_daily o ON o.run_id=m.run_id AND o.tg_id<>m.tg_id "
            "WHERE m.tg_id=? AND substr(m.closed_at, 1, 10)=? AND COALESCE(m.test, 0)=0", (tg_id, str(day or today())))})


def day_view(tg_id, cars=None, pair=False, manual=()):
    """Звіт за день для екрана: що вже вписано і чи все. None — сьогодні людина в рейс не їздила, звітувати нема про що.
    pair — сьогодні їде не сама: на екрані нагадуємо писати лише свої ящики."""
    cars = cars_today(tg_id) if cars is None else cars
    r = day_get(tg_id)
    if not cars and not r:
        return None
    r = r or {}
    return {"boxes": r.get("boxes"), "sent": r.get("sent"), "received": r.get("received"),
            "ok": None if r.get("ok") is None else bool(r["ok"]), "car": r.get("damage_vehicle") or "",
            "desc": r.get("damage_desc") or "", "cars": cars, "pair": bool(pair),
            "manual": list(manual), "hand": r.get("boxes") if manual else None,      # фірми, де ящики пишуть від руки, і вписане число
            "done": r.get("ok") is not None and (not manual or r.get("boxes") is not None)}


def day_save(tg_id, d, test=False, cars=None, manual=False):
    """Записує звіт за день (можна частинами й кілька разів — чинне останнє). Порожнє поле = ще не вписано.
    Повертає (запис, чи це нове пошкодження, що було до цього). Кидає ValueError з текстом для водія."""
    if not isinstance(d, dict):
        raise ValueError("Нема що записати")
    cars = cars_today(tg_id) if cars is None else cars
    was = day_get(tg_id) or {}
    num = lambda k, name: None if d.get(k) in (None, "") else _count(d.get(k), name, 3000)      # noqa: E731
    rec = {"boxes": num("boxes", "Ящики") if manual else None,   # ящики — з точок; від руки лише там, де так вирішив власник (Белка)
           "sent": num("sent", "Відправив"), "received": num("received", "Отримав"),
           "ok": None, "damage_vehicle": "", "damage_desc": ""}
    if d.get("ok") is True:
        rec["ok"] = 1
    elif d.get("ok") is False:
        desc = " ".join(str(d.get("desc") or "").split())[:500]
        car = d.get("car") if d.get("car") in cars else (cars[0] if len(cars) == 1 else "")
        if not car:
            raise ValueError("Яке авто пошкоджено?")
        if len(desc) < 3:
            raise ValueError("Опиши пошкодження кількома словами")
        rec.update(ok=0, damage_vehicle=car, damage_desc=desc)
    fresh = rec["ok"] == 0 and (was.get("ok") != 0 or was.get("damage_vehicle") != rec["damage_vehicle"]
                                or was.get("damage_desc") != rec["damage_desc"])
    photo = None if fresh or rec["ok"] != 0 else was.get("damage_photo")
    with store.db() as c:
        c.execute("INSERT OR REPLACE INTO reys_day(tg_id, day, boxes, sent, received, ok, damage_vehicle, damage_desc, "
                  "damage_photo, test, ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (tg_id, today(), rec["boxes"], rec["sent"], rec["received"], rec["ok"], rec["damage_vehicle"],
                   rec["damage_desc"], photo, 1 if test else 0, store.now()))
    apply_day(tg_id)
    return rec, fresh, was


def apply_day(tg_id, day=None):
    """Кладе числа дня на останній за день рядок людини; з решти її рядків дня ящики, пошту й стан авто прибирає —
    щоб сума за день була рівно тим, що людина вписала."""
    day = str(day or today())
    r = day_get(tg_id, day) or {}
    with store.db() as c:
        mine = [x["run_id"] for x in c.execute(
            "SELECT run_id FROM reys_daily WHERE tg_id=? AND substr(closed_at, 1, 10)=? ORDER BY COALESCE(test, 0) DESC, "
            "closed_at, run_id", (tg_id, day))]                     # справжні рейси — останніми: числа йдуть у справжній
        if not mine:
            return
        c.execute(f"UPDATE reys_daily SET boxes_sent=0, boxes_received=0, vehicle_ok=NULL, "
                  f"damage_vehicle='', damage_desc='', damage_photo=NULL, src='reys-part' WHERE tg_id=? AND run_id IN "
                  f"({','.join('?' * len(mine))})", (tg_id, *mine))
        if r:
            c.execute("UPDATE reys_daily SET boxes_sent=?, boxes_received=?, vehicle_ok=?, damage_vehicle=?, "
                      "damage_desc=?, damage_photo=?, src=? WHERE tg_id=? AND run_id=?",
                      (r["sent"] or 0, r["received"] or 0, r["ok"], r["damage_vehicle"] or "",
                       r["damage_desc"] or "", r["damage_photo"], "reys" if r["ok"] is not None else "reys-part",
                       tg_id, mine[-1]))
        # ящики, вписані від руки (фірма, де на точках їх не рахують): на останній за день рядок такого рейсу
        auto = sorted(engine.box_firms())
        hand = [x["run_id"] for x in c.execute(
            f"SELECT d.run_id FROM reys_daily d JOIN reys_runs r ON r.id=d.run_id WHERE d.tg_id=? AND substr(d.closed_at, 1, 10)=? "
            f"AND COALESCE(r.firm, 'pk') NOT IN ({','.join('?' * len(auto)) or "''"}) "
            f"AND r.data NOT LIKE '%\"demo\": true%' ORDER BY COALESCE(d.test, 0) DESC, d.closed_at, d.run_id", (tg_id, day, *auto))]
        if hand:
            c.execute(f"UPDATE reys_daily SET boxes=0, full_boxes=0 WHERE tg_id=? AND run_id IN ({','.join('?' * len(hand))})", (tg_id, *hand))
            if r and r.get("boxes") is not None:
                c.execute("UPDATE reys_daily SET boxes=?, full_boxes=? WHERE tg_id=? AND run_id=?", (r["boxes"], r["boxes"], tg_id, hand[-1]))


def missing(day=None):
    """Хто сьогодні здав касу справжнього рейсу, а звіту за день (ящики й стан авто) ще не здав — для нагадування ботом."""
    day = str(day or today())
    with store.db() as c:
        rode = {r["tg_id"] for r in c.execute("SELECT DISTINCT tg_id FROM reys_daily WHERE substr(closed_at, 1, 10)=? "
                                              "AND COALESCE(test, 0)=0", (day,))}
        done = {r["tg_id"] for r in c.execute("SELECT tg_id FROM reys_day WHERE day=? AND ok IS NOT NULL", (day,))}
    return sorted(rode - done)


def write_row(run_id, run, tg_id, team, last, test):
    """Рядок людини за рейс — коли вона здає свою касу (і всім, хто їхав, коли рейс закривається). Точки — ті, які
    відмітила сама; хто здає останнім, тому йдуть і відмітки не з екіпажу. Здає вдруге в тому ж рейсі — рядок оновлюється.
    Швидко й без мережі: штуки та кілометри дописуються слідом (enrich), числа дня — зі звіту за день (apply_day)."""
    started, _ = store.run_times(run_id)
    closed = store.now()
    try:
        hours = round((datetime.fromisoformat(closed) - datetime.fromisoformat(started)).total_seconds() / 3600, 1)
    except (TypeError, ValueError):
        hours = None
    t = engine.tally(run, tg_id, team)                            # точки, ящики й гроші — того, хто відмітив точку
    points = t["points"]
    route = "Навчальний рейс" if run.get("demo") else (run.get("title") or f"Путівка {run.get('sheet_no', '')}".strip())
    row = dict(run_id=run_id, tg_id=tg_id, day=run.get("day", ""), sheet_ref=run.get("sheet_ref", ""), route=route,
               vehicle=",".join(run.get("vehicles") or []), boxes=t["boxes"], points=points, pieces=None, boxes_received=0, boxes_sent=0,
               vehicle_ok=None, damage_vehicle="", damage_desc="", damage_photo=None, hours_fact=hours, km=None, km_detail=None,
               share=1.0, km_owner=1 if team and tg_id == team[0] else 0, full_boxes=t["boxes"], full_points=points, full_pieces=None,
               cash=t["cash"], cash_due=t["cash_due"], debt_cash=t["debt_cash"], debt_due=t["debt_due"],
               started_at=started, closed_at=closed, test=1 if test else 0, src="reys-part", sent=0, sent_mode=None,
               vehicle_log=json.dumps(run.get("vehicle_log") or [], ensure_ascii=False), ts=closed)
    with store.db() as c:
        if c.execute("SELECT 1 FROM reys_daily WHERE run_id=? AND tg_id=?", (run_id, tg_id)).fetchone():
            c.execute("UPDATE reys_daily SET points=?, full_points=?, boxes=?, full_boxes=?, cash=?, cash_due=?, debt_cash=?, debt_due=?, "
                      "hours_fact=?, closed_at=?, vehicle=?, vehicle_log=?, ts=? WHERE run_id=? AND tg_id=?",
                      (points, points, t["boxes"], t["boxes"], t["cash"], t["cash_due"], t["debt_cash"], t["debt_due"], hours, closed,
                       row["vehicle"], row["vehicle_log"], closed, run_id, tg_id))
        else:
            c.execute(f"INSERT INTO reys_daily({', '.join(FIELDS)}) VALUES({', '.join('?' * len(FIELDS))})",
                      tuple(row[f] for f in FIELDS))
    apply_day(tg_id, closed[:10])
    return row


def recount(run_id, run, team):
    """Ящики на точці виправили вже після здачі каси: числа в рядках рейсу перераховуються."""
    with store.db() as c:
        for r in c.execute("SELECT tg_id FROM reys_daily WHERE run_id=?", (run_id,)).fetchall():
            t = engine.tally(run, r["tg_id"], team)
            c.execute("UPDATE reys_daily SET points=?, full_points=?, boxes=?, full_boxes=?, ts=? WHERE run_id=? AND tg_id=?",
                      (t["points"], t["points"], t["boxes"], t["boxes"], store.now(), run_id, r["tg_id"]))
    for t_id in team:
        apply_day(t_id)


def has_row(run_id, tg_id) -> bool:
    with store.db() as c:
        return bool(c.execute("SELECT 1 FROM reys_daily WHERE run_id=? AND tg_id=?", (run_id, tg_id)).fetchone())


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


async def enrich(run_id, run, tg_id):
    """Після здачі каси, вже без водія: штуки з 1С (з точок, які відмітила ця людина), кілометри з GPS, і — якщо
    ввімкнено — запис у старий звіт. Пробіг дня стоїть на останньому за день рядку людини: в ранішому він був би неповним."""
    mine = dict(run, stops=[s for s in run["stops"] if s.get("status") and s["status"].get("h") and
                            s["status"].get("by") == tg_id])
    if not any(h.get("by") != tg_id for h in run.get("handovers") or []):
        mine = run                                                 # здавав один — усі точки рейсу його
    try:
        n = await pieces(mine)
    except Exception as e:                                         # 1С мовчить — звіт лишається без штук
        log.warning("reys: штуки з 1С не взято: %s", e)
        n = None
    km = None
    if KM_FOR and run.get("vehicles"):
        try:
            km = await _call(KM_FOR, list(run["vehicles"]), run.get("day", ""))
        except Exception as e:
            log.warning("reys: кілометри не взято: %s", e)
    with store.db() as c:
        if n is not None:
            c.execute("UPDATE reys_daily SET full_pieces=?, pieces=? WHERE run_id=? AND tg_id=?", (n, n, run_id, tg_id))
        if km:
            detail = km[1] if isinstance(km[1], str) else json.dumps(km[1], ensure_ascii=False)
            day = c.execute("SELECT substr(closed_at, 1, 10) AS d FROM reys_daily WHERE run_id=? AND tg_id=?", (run_id, tg_id)).fetchone()
            if day:
                c.execute("UPDATE reys_daily SET km=NULL, km_detail=NULL WHERE tg_id=? AND substr(closed_at, 1, 10)=? AND run_id<>?",
                          (tg_id, day["d"], run_id))
            c.execute("UPDATE reys_daily SET km=?, km_detail=? WHERE run_id=? AND tg_id=?", (km[0], detail, run_id, tg_id))
    await push_day(tg_id)


SIG = ("boxes", "points", "pieces", "boxes_received", "boxes_sent", "vehicle_ok", "damage_vehicle", "damage_desc",
       "damage_photo", "hours_fact", "km", "vehicle", "closed_at", "src", "cash", "debt_cash")


async def push_day(tg_id, day=None):
    """Запис у старий звіт (лише з REYS_TO_REPORTS=1): усі сьогоднішні рядки людини. Новий рядок іде як є; уже надісланий,
    якщо він змінився (дописали ящики чи пошту, здали ще одну касу), іде ще раз із позначкою amend="day" — бот має
    замінити ним попередній, а не додати. Навчальні й пробні рейси в зарплату не йдуть ніколи."""
    if os.environ.get("REYS_TO_REPORTS") != "1" or not TO_REPORTS:
        return
    with store.db() as c:
        got = [dict(r) for r in c.execute("SELECT * FROM reys_daily WHERE tg_id=? AND substr(closed_at, 1, 10)=? "
                                          "AND COALESCE(test, 0)=0 ORDER BY closed_at, run_id", (tg_id, str(day or today())))]
    for r in got:
        sig = json.dumps([r.get(k) for k in SIG], ensure_ascii=False)
        if r["sent"] and r.get("sent_sig") == sig:
            continue
        row = {k: v for k, v in r.items() if k != "sent_sig"}
        try:
            # бот відповідає: 'written' — записав у старий звіт; 'checked' — водій уже заповнив його сам, лише звірено;
            # нічого — не надіслано, рядок лишається з sent=0
            how = await _call(TO_REPORTS, dict(row, amend="day") if r["sent"] else row)
            if how:
                with store.db() as c:
                    c.execute("UPDATE reys_daily SET sent=1, sent_mode=?, sent_sig=? WHERE run_id=? AND tg_id=?",
                              (str(how)[:20], sig, r["run_id"], tg_id))
            else:
                log.warning("reys: старий звіт рядок не прийняв (рейс %s, водій %s)", r["run_id"], tg_id)
        except Exception:
            log.exception("reys: рядок звіту за день не записано (рейс %s, водій %s)", r["run_id"], tg_id)


def start_push(tg_id):
    task = asyncio.get_running_loop().create_task(push_day(tg_id))
    TASKS.add(task)
    task.add_done_callback(TASKS.discard)
    return task


def start_enrich(run_id, run, tg_id):
    task = asyncio.get_running_loop().create_task(enrich(run_id, run, tg_id))
    TASKS.add(task)
    task.add_done_callback(TASKS.discard)
    return task


async def drain():
    """Дочекатись фонових дописів (для перевірок)."""
    while TASKS:
        await asyncio.gather(*list(TASKS), return_exceptions=True)


# ---------- фото пошкодження ----------

def wait_photo(tg_id):
    with store.db() as c:
        c.execute("INSERT OR REPLACE INTO reys_photo_wait(tg_id, run_id, ts) VALUES(?,?,?)", (tg_id, 0, store.now()))


def photo_wait(tg_id, max_hours=12):
    """Чи чекаємо від цієї людини фото пошкодження зі звіту за день (None — не чекаємо)."""
    with store.db() as c:
        r = c.execute("SELECT run_id, ts FROM reys_photo_wait WHERE tg_id=?", (tg_id,)).fetchone()
    if not r or (datetime.now() - datetime.fromisoformat(r["ts"])).total_seconds() > max_hours * 3600:
        return None
    return r["run_id"]


def set_photo(tg_id, file_id):
    """Фото лягає у звіт за день цієї людини (останній, де є пошкодження). Повертає той запис або {}."""
    with store.db() as c:
        r = c.execute("SELECT * FROM reys_day WHERE tg_id=? AND ok=0 ORDER BY day DESC LIMIT 1", (tg_id,)).fetchone()
        c.execute("DELETE FROM reys_photo_wait WHERE tg_id=?", (tg_id,))
        if not r:
            return {}
        c.execute("UPDATE reys_day SET damage_photo=? WHERE tg_id=? AND day=?", (file_id, tg_id, r["day"]))
    apply_day(tg_id, r["day"])
    return dict(r)
