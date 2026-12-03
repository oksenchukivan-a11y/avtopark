"""Зведення по водіях: рахунок кожному за день або за період (власник 03.12: «щоб у кожного процесу був рахунок»).

Що в ньому: скільки точок закрив, скільки грошей зібрав із тих, що мав зібрати, скільки боргів забрав, скільки точок
лишилось без грошей і чому, скільки разів товар повернувся, чи здана каса і чи є звіт за день. Це основа для показників
і премій: спершу кілька тижнів просто дивимось на числа, потім власник ставить пороги.

Нічого нового водій не вводить — усе береться з відміток у рейсі. Навчальні й пробні рейси не рахуються.
Зведення нікуди не шлеться саме: його бере той, хто веде бота (GET /internal/day_digest), або власник командою /reys_den."""
from datetime import date, datetime

from . import clock, daily, engine, store

KEYS = ("runs", "points", "boxes", "cash", "due", "debt_cash", "debt_due", "none", "part", "acct", "back")


def _blank(name):
    return dict({k: 0 for k in KEYS}, name=name, hold=0.0, no_report=False)


def _person(run, uid, team):
    """Що зроблено цією людиною в рейсі. «На рахунок» з належного прибираємо: готівки там і не мало бути."""
    t, closer = engine.tally(run, uid, team), engine.final_by(run)
    out = {"points": t["points"], "cash": t["cash"], "due": t["cash_due"], "debt_cash": t["debt_cash"], "debt_due": t["debt_due"],
           "none": 0, "part": 0, "acct": 0, "back": 0}
    for st in run["stops"]:
        s = st.get("status")
        if not s or not (s.get("by") == uid or (s.get("by") not in team and closer == uid)):
            continue
        if s.get("reason") == "acct":
            out["acct"] += 1
            out["due"] -= s.get("due") or 0
        elif s.get("kind") == "back":
            out["back"] += 1
        elif s.get("kind") == "none":
            out["none"] += 1
        elif s.get("kind") == "part":
            out["part"] += 1
    return out


def rows(first=None, last=None):
    """Рядок на кожного водія за дні від first до last включно (за днем здачі каси)."""
    first = str(first or clock.today())
    last = str(last or first)
    names, acc = store.known_people(), {}
    with store.db() as c:
        got = c.execute("SELECT d.run_id, d.tg_id, d.boxes, r.data, r.sheet_ref FROM reys_daily d JOIN reys_runs r ON r.id=d.run_id "
                        "WHERE COALESCE(d.test, 0)=0 AND substr(d.closed_at, 1, 10)>=? AND substr(d.closed_at, 1, 10)<=? "
                        "ORDER BY d.closed_at, d.run_id", (first, last)).fetchall()
        live = c.execute("SELECT id, tg_id, sheet_ref, data, ver FROM reys_runs WHERE status='open'").fetchall() if last >= str(clock.today()) else []
    seen = set()
    for r in got:
        run = store._load({"data": r["data"], "ver": 0})
        if run.get("demo") or run.get("snap"):
            continue
        uid = r["tg_id"]
        seen.add((r["run_id"], uid))
        a = acc.setdefault(uid, _blank(names.get(uid) or str(uid)))
        p = _person(run, uid, store.crew(r["sheet_ref"] or "") or [uid])
        a["runs"] += 1
        a["boxes"] += r["boxes"] or 0
        for k, v in p.items():
            a[k] = round(a[k] + v, 2)
    trial = set(store.TRIAL())
    for r in live:                                       # рейси, що ще йдуть: гроші на руках і зроблене в них
        run = store._load(r)
        if run.get("demo") or run.get("snap") or r["tg_id"] in trial:
            continue
        team = store.crew(r["sheet_ref"] or "") or [r["tg_id"]]
        for uid in team:
            if not engine.holds(run, uid):
                continue
            a = acc.setdefault(uid, _blank(names.get(uid) or str(uid)))
            a["hold"] = round(a["hold"] + engine.my_totals(run, uid, team)["hand"], 2)
            if (r["id"], uid) not in seen:               # своєї каси ще не здавав — його точки цього рейсу теж показуємо
                a["runs"] += 1
                for k, v in _person(run, uid, team).items():
                    a[k] = round(a[k] + v, 2)
    if first == last:
        for uid in daily.missing(first):
            if uid in acc:
                acc[uid]["no_report"] = True
    return [dict(v, tg_id=k) for k, v in sorted(acc.items(), key=lambda kv: kv[1]["name"])]


def _pct(part, whole):
    return f" ({round(100 * part / whole)} %)" if whole > 0.005 else ""


def _dm(iso):
    return f"{iso[8:10]}.{iso[5:7]}"


def text(first=None, last=None):
    """Зведення одним повідомленням (HTML). Порожній рядок — рейсів за ці дні не було."""
    first = str(first or clock.today())
    last = str(last or first)
    got = rows(first, last)
    if not got:
        return ""
    head = f"📊 <b>По водіях · {_dm(first)}" + (f"–{_dm(last)}" if last != first else "") + "</b>"
    out = [head]
    for r in got:
        line = [f"\n<b>{r['name']}</b> · точок {r['points']}" + (f" · ящиків {round(r['boxes'])}" if r["boxes"] else "")]
        line.append(f"💵 {engine.money(r['cash'])} з {engine.money(r['due'])}{_pct(r['cash'], r['due'])}")
        if r["debt_due"] > 0.005:
            line.append(f"🔴 борги: {engine.money(r['debt_cash'])} з {engine.money(r['debt_due'])}{_pct(r['debt_cash'], r['debt_due'])}")
        bits = [f"без грошей {r['none']}" if r["none"] else "", f"частково {r['part']}" if r["part"] else "",
                f"на рахунок {r['acct']}" if r["acct"] else "", f"товар повернувся {r['back']}" if r["back"] else ""]
        if any(bits):
            line.append("Точки: " + " · ".join(b for b in bits if b))
        warn = [f"касу не здано: {engine.money(r['hold'])}" if r["hold"] > 0.005 else "", "звіту за день немає" if r["no_report"] else ""]
        if any(warn):
            line.append("⚠️ " + " · ".join(w for w in warn if w))
        out.append("\n".join(line))
    return "\n".join(out)


def parse_days(args, today=None):
    """«03.12» або «01.12 07.12» → (перший день, останній день). Порожньо — сьогодні. Кидає ValueError."""
    today = today or clock.today()
    days = []
    for w in (args or "").split()[:2]:
        d, _, m = w.partition(".")
        day = date(today.year, int(m), int(d))
        days.append(day if day <= today else date(today.year - 1, int(m), int(d)))
    if not days:
        return today, today
    return (days[0], days[-1]) if days[0] <= days[-1] else (days[-1], days[0])
