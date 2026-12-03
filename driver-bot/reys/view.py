"""Готує рейс для екрана застосунку: усі суми й підписи рахує сервер, екран тільки малює."""
import os

from . import engine as e
from . import store, tail, zabir
from .tags import LABELS, driver_comment

SKIP_WHY = {"SV": "самовивіз", "NP": "Нова пошта", "DATE": "доставка в інший день", "HOLD": "склад сьогодні не відвантажує",
            "NOLOAD": "товару нема в машині",
            "DISPUTE": "не платить · розбирається менеджер"}


def dm(iso: str) -> str:
    return f"{iso[8:10]}.{iso[5:7]}" if iso and len(iso) >= 10 else ""


def _debt_name(d):
    if d["no"] == "борг":
        return "за попередні накладні"
    if d["no"] == "давня":
        return "давня накладна"
    return f"№ {d['no']}" + (f" від {dm(d['date'])}" if d.get("date") else "")


def prefixes():
    """Напрямок, який 1С сама пише першим словом в імені менеджера. Перекривається таблицею напрямків."""
    raw = os.environ.get("REYS_PREFIXES", "Манікюр=манікюр,Niceme=волосся")
    return {k.strip().casefold(): v.strip() for k, _, v in (x.partition("=") for x in raw.split(",")) if k.strip() and v.strip()}


ICONS = {"волосся": "💇‍♀️✂️", "манікюр": "💅"}     # рішення власника 27.11: напрямок картинкою, а не словом


def mgr_view(name, people):
    """Менеджер для кнопки дзвінка: «Манікюр Прізвище Ім'я» → підпис «💅 Ім'я»."""
    name = e.clean(name)
    phone, direction = people.get(store.key(name), ("", ""))
    words = name.split()
    by_prefix = prefixes().get(words[0].casefold(), "") if len(words) > 1 else ""
    if by_prefix:
        words = words[1:]                               # префікс-напрямок у підписі не повторюємо
    direction = direction or by_prefix
    short = (words[1] if len(words) > 1 else " ".join(words)) if direction else " ".join(words)
    icon = ICONS.get(direction.casefold(), "")
    label = f"{icon} {short}" if icon else short + (f" · {direction}" if direction else "")
    return {"name": name, "short": short, "dir": direction, "phone": phone or "", "label": label}


def stop_view(st, i, people, day=None):
    ride = e.riding(st)
    stale = {x["ref"] for x in ride if e.is_old(x, day)}        # старі накладні: товар давно віддано, лише оплата
    free = e.free(st)
    comments = []
    for inv in st["inv"]:
        c = driver_comment(inv["comment"])
        if c and c not in comments:
            comments.append(c)
    flags = sorted({t for inv in ride for t in inv["tags"]} & {"CALL", "DEBT", "RET"})
    wait = []
    for inv in st["inv"]:
        why = [SKIP_WHY[t] for t in e.OFF if t in inv["tags"]]
        if why:
            wait.append({"no": inv["no"], "sum": inv["sum"], "why": why[0], "when": dm(inv.get("deliver", "")),
                         "ref": inv["ref"], "noload": "NOLOAD" in inv["tags"],       # «нема в машині» водій може скасувати
                         "dispute": "DISPUTE" in inv["tags"]})                        # «не платить» — теж
    mgrs = [mgr_view(n, people) for n in e.managers(st)]
    many = len(mgrs) > 1
    mgr = mgrs[0]["name"] if mgrs else ""
    s = st["status"]
    return {
        "i": i, "where": st["where"], "name": st["name"], "addr": st["addr"], "manager": mgr,
        "mgrs": mgrs, "debt_mgrs": e.debt_managers(st), "phones": st.get("phones") or [],
        "comments": comments, "flags": [LABELS[t] for t in flags], "free": free,
        "zabir": zabir.view(st), "zabir_ask": driver_comment(zabir.asks(st)), "credit": e.credit(st),      # забране з минулих накладних
        "due": e.due(st), "today": e.today_due(st), "debt": e.debt_due(st),
        "ride": [{"ref": x["ref"], "no": x["no"], "sum": x["sum"], "orig": e.orig_sum(st, x), "bo": "BO" in x["tags"],
                  "mgr": e.clean(x.get("manager", "")), "who": mgr_view(x.get("manager", ""), people)["short"] if many else "", "tail": tail.label(x),
                  "old": x["ref"] in stale, "date": dm(x.get("date", ""))} for x in ride],
        "old": sorted({dm(x.get("date", "")) for x in ride if x["ref"] in stale}),      # дати старих накладних — для плашки в списку
        "tails": sorted({tail.label(x) for x in ride if x.get("tail")}),      # звідки накладна, якої не було в путівці
        "after": round(sum(x["sum"] for x in ride), 2) if e.has_cuts(st) else None,   # «після повернення»
        "wait": wait,
        "debts": [{"name": _debt_name(d), "sum": d["sum"], "mgr": e.clean(d.get("manager", "")),
                   "who": mgr_view(d.get("manager", ""), people)["short"] if many else ""}
                  for d in sorted(e.debts(st), key=lambda d: d.get("date", ""))],
        "pay": [{"k": k, "name": _debt_name(p) if p["old"] else
                 f"№ {p['no']} · стара від {dm(p.get('date', ''))}" if p["ref"] in stale else f"№ {p['no']} · сьогодні", "sum": p["sum"],
                 "old": p["old"]} for k, p in enumerate(e.payable(st))],
        "over": round(-st["sheet_debt"], 2) if st["sheet_debt"] <= -e.MIN_DEBT else 0,
        "probs": [{"text": e.prob_txt(p), "cut": p["cut"]}
                  for p in st["probs"]],
        "status": None if not s else {
            "kind": s["kind"], "text": s["text"], "cash": s["cash"], "reason": s.get("reason", ""),
            "alloc": [{"no": a["no"], "paid": a["paid"], "of": a["of"]} for a in s["alloc"] if a["paid"] > 0]},
    }


def run_view(run, uid=None, crew=None):
    """uid — для кого екран: в екіпажі каса в кожного своя, тож гроші й витрати показуємо лише його нездані."""
    people = store.people()
    stops = [stop_view(st, i, people, run.get("day")) for i, st in enumerate(run["stops"])]
    t = e.my_totals(run, uid, crew or [uid]) if uid else e.totals(run)
    who = store.known_people() if uid and crew and len(crew) > 1 else {}
    for sv, st in zip(stops, run["stops"]):               # хто відмітив і чи вже здано — щоб не було суміші
        if sv["status"]:
            by = st["status"].get("by")
            sv["status"].update(handed=e.handed(st), mine=by == uid if uid else True,
                                by=(who.get(by) or "") if who and by != uid else "")
            c = st["status"].get("credit") if who else None     # кому зараховано точку: просили «навпіл» чи «віддати»
            if c and (by == uid or c.get("to") == uid):
                sv["status"]["credit"] = {"mode": c.get("mode"), "ok": bool(c.get("ok")), "to_me": c.get("to") == uid,
                                          "who": who.get(by if c.get("to") == uid else c.get("to")) or "напарник"}
    left = round(sum(s["due"] for s in stops if s["where"] == "route" and not s["status"]), 2)
    order = [s["i"] for s in stops if s["where"] == "route"]
    title = "Демо-рейс" if run.get("demo") else (run.get("title") or f"Рейс {dm(run['day'])}")
    names = store.known_people()
    team = [] if run.get("demo") or run.get("snap") else store.crew(run.get("sheet_ref", ""))
    return {"title": title, "demo": bool(run.get("demo")), "trial": bool(run.get("demo") or run.get("snap")),
            "closed": bool(run.get("closed")),
            "crew": [names.get(t, str(t)) for t in team], "ver": run.get("_ver", 0),
            "vehicles": run.get("vehicles") or [], "post": run.get("post") or None,
            "old_line": e.old_line(run),                              # рядок підсумку про старі накладні
            "stops": stops, "order": order, "left_sum": left, "totals": t,
            "expenses": [{"kind": x["kind"], "sum": x["sum"], "k": k} for k, x in enumerate(run["expenses"])
                         if not x.get("h") and (not uid or x.get("by", uid) == uid or t.get("last"))],
            "reasons": e.REASONS, "problems": e.PROBLEMS, "other_kinds": list(e.OTHER_KINDS),
            "reason_btn": e.REASON_BTN, "reason_icons": e.REASON_ICONS, "problem_icons": e.PROBLEM_ICONS}
