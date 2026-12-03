"""Правила рейсу: скільки до збору, як розкласти оплату, коли рейс можна здати."""
import os
from datetime import date, datetime

REASONS = {"acct": "скине на рахунок", "mgr": "домовилась з менеджером",
           "nomoney": "нема грошей", "closed": "зачинено",
           "atpoint": "залишив на точці", "other": "залишив у іншого клієнта"}
LEAVE = {"nomoney", "atpoint", "other"}     # товар лишається без грошей: у боржника — тільки з дозволу менеджера
PROBLEMS = {"miss": "не вистачає", "wrong": "не той товар", "dmg": "пошкоджено", "refuse": "клієнт відмовився"}
# Одні й ті самі значки в застосунку, у чаті й у звітах (власник 28.11: «чого в одному зробив, в іншому ні»)
PROBLEM_ICONS = {"miss": "➖", "wrong": "🔁", "dmg": "🧴💥", "refuse": "🙅"}
REASON_ICONS = {"acct": "💳", "mgr": "🤝", "nomoney": "🤷⏳", "closed": "🔒", "atpoint": "📦🚪", "other": "↪️"}
REASON_BTN = {"acct": "Скине на рахунок", "mgr": "Домовилась з менеджером", "nomoney": "Нема грошей",
              "closed": "Зачинено, нікого нема", "atpoint": "Залишив на точці", "other": "Залишив у іншого клієнта"}
MIN_DEBT = 10.0     # борг менший за це водієві не показуємо і не збираємо


def money(x: float) -> str:
    """1501 → «1 501 ₴», 2007.01 → «2 007,01 ₴»."""
    x = round(x + 0.0, 2)
    whole = abs(x - round(x)) < 0.005
    s = f"{x:,.0f}" if whole else f"{x:,.2f}"
    return s.replace(",", " ").replace(".", ",") + " ₴"


OFF = ("SV", "NP", "DATE", "HOLD", "NOLOAD", "DISPUTE")      # з цими позначками накладна сьогодні не їде; HOLD — склад не погодив її на цей день


def old_days() -> int:
    """Накладна, старша за стільки днів від дня рейсу, — «стара»: товар давно віддано, їдемо лише по гроші."""
    try:
        return max(0, int(os.environ.get("REYS_OLD_DAYS", "3")))
    except ValueError:
        return 3


def is_old(inv, day) -> bool:
    """Стара неоплачена накладна в маршруті (власник 01.12): менеджер закриває дебіторку й ставить у путівку накладну,
    товар за якою віддали тижні тому. Не стара — та, яку «Рейс» сам дописав як перенесену чи нову (товар їде сьогодні),
    і та, де менеджер у заявці сам призначив доставку на ці дні («на понеділок»)."""
    if inv.get("tail"):
        return False
    try:
        ride = date.fromisoformat(str(day)[:10])
        if (ride - date.fromisoformat(str(inv.get("date"))[:10])).days <= old_days():
            return False
        due_day = inv.get("due_day")
        return not (due_day and (ride - date.fromisoformat(due_day)).days <= old_days())
    except (TypeError, ValueError):
        return False


def old_rows(run):
    """Усі старі накладні рейсу з тим, чим скінчилось: 'dispute' — клієнт не платить, розбирається менеджер;
    'paid' / 'part' — заплатив усе чи частину; 'open' — ще не відмічено або грошей не дали з іншої причини."""
    out = []
    for st in run["stops"]:
        paid = {a.get("ref"): a for a in ((st.get("status") or {}).get("alloc") or [])}
        for inv in st["inv"]:
            tg = set(inv["tags"])
            if not is_old(inv, run.get("day")) or tg & {"SV", "NP", "DATE", "HOLD", "NOLOAD"}:
                continue
            a = paid.get(inv["ref"])
            state = "dispute" if "DISPUTE" in tg else "open" if not a or a["paid"] < 0.005 else \
                "paid" if a["paid"] >= a["of"] - 0.005 else "part"
            out.append({"stop": st["name"], "client_ref": st.get("key", ""), "no": inv["no"], "ref": inv["ref"], "sum": inv["sum"],
                        "date": inv.get("date", ""), "manager": clean(inv.get("manager", "")), "state": state,
                        "note": (inv.get("dispute") or {}).get("note", "")})
    return out


def old_line(run) -> str:
    """Рядок підсумку: «старі накладні: 3 · 4 200 ₴ (оплачено 1, не платить 2) — Оля 2, Саша 1». Порожньо — старих нема."""
    rows = old_rows(run)
    if not rows:
        return ""
    by = {}
    for r in rows:
        by[r["manager"] or "без менеджера"] = by.get(r["manager"] or "без менеджера", 0) + 1
    n = lambda s: sum(1 for r in rows if r["state"] == s)      # noqa: E731
    bits = [f"оплачено {n('paid')}"] * bool(n("paid")) + [f"частково {n('part')}"] * bool(n("part")) + \
           [f"не платить {n('dispute')}"] * bool(n("dispute")) + [f"без грошей {n('open')}"] * bool(n("open"))
    return (f"старі накладні: {len(rows)} · {money(sum(r['sum'] for r in rows))} ({', '.join(bits)}) — " +
            ", ".join(f"{m} {k}" for m, k in sorted(by.items(), key=lambda x: -x[1])))


def riding(st):
    """Сьогоднішні накладні, які справді їдуть у рейсі."""
    return [i for i in st["inv"] if not set(OFF) & set(i["tags"])]


def free(st) -> bool:
    """Менеджер написав «без оплати» на все, що їде."""
    r = riding(st)
    return bool(r) and all("BO" in i["tags"] for i in r)


def debts(st):
    """Старі неоплачені накладні. Поки не завантажені з 1С — один рядок із путівки."""
    if st["debts"] is not None:
        return [d for d in st["debts"] if d["sum"] >= MIN_DEBT]
    if st["sheet_debt"] >= MIN_DEBT:
        return [{"ref": "", "no": "борг", "date": "", "sum": st["sheet_debt"]}]
    return []


def credit(st) -> float:
    """Товар, який водій забрав у клієнта з минулих накладних (картка №176): на цю суму клієнт сьогодні платить менше."""
    return round(sum(p.get("sum") or 0 for t in st.get("zabir") or [] for p in t.get("items") or []), 2)


def today_due(st) -> float:
    return round(sum(p["sum"] for p in payable(st) if not p["old"]), 2)


def debt_due(st) -> float:
    return round(sum(p["sum"] for p in payable(st) if p["old"]), 2)


def due(st) -> float:
    return round(today_due(st) + debt_due(st), 2)


def payable(st):
    """Усе, за що можна взяти гроші: спершу старі накладні від найдавнішої, потім сьогоднішні."""
    old = [{"ref": d["ref"], "no": d["no"], "sum": d["sum"], "old": True, "date": d.get("date", "")}
           for d in sorted(debts(st), key=lambda d: d.get("date", ""))]
    new = [{"ref": i["ref"], "no": i["no"], "sum": i["sum"], "old": False, "date": i["date"]}
           for i in riding(st) if "BO" not in i["tags"]]
    rest = credit(st)                      # забране гасить спершу сьогоднішні накладні, решта — борг від найдавнішого
    for p in new + old:
        cut = round(float(min(rest, p["sum"])), 2)
        p["full"], p["credit"], p["sum"] = p["sum"], cut, round(p["sum"] - cut, 2)
        rest = round(rest - cut, 2)
    return old + new


def allocate(st, amount: float):
    """Розкладає суму від найстарішої накладної. Повертає (розклад, надлишок)."""
    rest, out = round(amount, 2), []
    for p in payable(st):
        paid = round(min(rest, p["sum"]), 2)
        rest = round(rest - paid, 2)
        out.append({"ref": p["ref"], "no": p["no"], "paid": paid, "of": p["sum"], "old": p["old"]})
    return out, rest


def _stamp(st, tg_id, **kw):
    st["status"] = {"ts": datetime.now().isoformat(timespec="seconds"), "by": tg_id,
                    "due": due(st), "debt": debt_due(st), "cash": 0.0, "alloc": [], **kw}


def pay(st, tg_id, picked, note="забрав"):
    """picked — список (ref, скільки). Усе інше лишається боргом."""
    want = dict(picked)
    alloc = [{"ref": p["ref"], "no": p["no"], "paid": round(want.get(p["ref"], 0.0), 2), "of": p["sum"],
              "old": p["old"], "full": p["full"], "credit": p["credit"]} for p in payable(st)]
    cash = round(sum(a["paid"] for a in alloc), 2)
    kind = "paid" if abs(cash - due(st)) < 0.005 else "part"
    _stamp(st, tg_id, kind=kind, cash=cash, alloc=alloc, text=note if kind == "part" else "забрав усе")


def pay_all(st, tg_id):
    pay(st, tg_id, [(p["ref"], p["sum"]) for p in payable(st)])


def pay_today(st, tg_id):
    pay(st, tg_id, [(p["ref"], p["sum"]) for p in payable(st) if not p["old"]], note="тільки сьогоднішнє")


def pay_amount(st, tg_id, amount):
    """Довільна сума: розкладаємо від найстарішої. Надлишок не обліковуємо (решта водієві)."""
    alloc, _ = allocate(st, amount)
    pay(st, tg_id, [(a["ref"], a["paid"]) for a in alloc], note="частково")


def mark_none(st, tg_id, reason, left=True):
    """Грошей не взяв. left=False — товар теж не залишив (зачинено або боржник)."""
    _stamp(st, tg_id, kind="none" if left else "back", text=REASONS.get(reason, reason), reason=reason)


def mark_given(st, tg_id):
    _stamp(st, tg_id, kind="given", text="віддав товар, без оплати")


def add_problem(st, inv_ref, kind, item, qty, price):
    """Нестача чи відмова: зменшує суму накладної, запис лишається для комірника."""
    for i in st["inv"]:
        if i["ref"] == inv_ref:
            cut = round(min(i["sum"], qty * price), 2)
            i["sum"] = round(i["sum"] - cut, 2)
            st["probs"].append({"inv": i["no"], "kind": kind, "item": item, "qty": qty, "cut": cut})
            return cut
    return 0.0


OTHER_KINDS = ("miss", "wrong", "dmg")      # де буває «інший товар» (відмова — завжди з накладної)
OTHER_ITEM = "інший товар, не з накладної"


def add_other(st, kind):
    """Рішення власника 26.11: «Інший товар» без пошуку — сума не змінюється, склад і менеджер розберуться по факту."""
    st["probs"].append({"inv": "—", "kind": kind, "item": OTHER_ITEM, "qty": 0, "cut": 0.0})


def orig_sum(st, inv):
    """Сума накладної, як її виписали: поточна плюс усе, що з неї зняли поверненнями й нестачами."""
    return round(inv["sum"] + sum(p["cut"] for p in st["probs"] if p["inv"] == inv["no"]), 2)


def has_cuts(st) -> bool:
    return any(p["cut"] for p in st["probs"])


def qty_txt(p):
    return f" ×{p['qty']:g}" if p.get("qty") else ""


def route(run):
    return [s for s in run["stops"] if s["where"] == "route"]


def open_stops(run):
    return [s for s in route(run) if not s["status"]]


def totals(run):
    """Підсумок рейсу для екрана здачі каси."""
    done = [s for s in run["stops"] if s["status"]]
    cash = round(sum(s["status"]["cash"] for s in done), 2)
    spent = round(sum(e["sum"] for e in run["expenses"]), 2)
    unpaid, why = 0.0, {}
    for s in done:
        st = s["status"]
        if st["kind"] in ("part", "none"):
            unpaid += st["due"] - st["cash"]
            why[st["text"]] = why.get(st["text"], 0) + 1
    return {"cash": cash, "spent": spent, "hand": round(cash - spent, 2),
            "paid_stops": sum(1 for s in done if s["status"]["cash"] > 0),
            "unpaid": round(unpaid, 2), "why": why,
            "back": sum(1 for s in done if s["status"]["kind"] == "back"),
            "probs": sum(len(s["probs"]) for s in run["stops"]),
            "left": len(open_stops(run)), "stops": len(route(run))}


# ---------- каса в екіпажі: кожен здає свою (власник 02.12) ----------
# «Вони їдуть удвох, один іде на одну точку, другий — на іншу, і здають кожен свою касу. Хай кожен відповідає за свою».
# Гроші точки — того, хто її відмітив (status.by). Здане позначається номером здачі (status.h, expense.h) і більше
# не міняється. Рейс закривається, коли всі точки відмічено і в жодного з екіпажу не лишилось незданого.

def handed(st) -> bool:
    """Точку вже здано в чиїйсь касі — її не виправити."""
    return bool(st.get("status") and st["status"].get("h"))


def _held(x, uid, team, mine):
    """Чи це незданий запис (відмітка або витрата): mine — саме цієї людини; інакше — когось іншого з екіпажу."""
    if not x or x.get("h"):
        return False
    return x.get("by") == uid if mine else (x.get("by") != uid and x.get("by") in team)


def holds(run, uid) -> bool:
    """У людини є нездане: гроші з точок, які вона відмітила, або її витрати."""
    return any(_held(s.get("status"), uid, (), True) for s in run["stops"]) or \
        any(_held(x, uid, (), True) for x in run.get("expenses") or [])


def others_hold(run, uid, team) -> bool:
    return any(_held(s.get("status"), uid, team, False) for s in run["stops"]) or \
        any(_held(x, uid, team, False) for x in run.get("expenses") or [])


def is_last(run, uid, team) -> bool:
    """Ця здача закриє рейс: усі точки відмічено, а в напарників нічого незданого немає."""
    return not open_stops(run) and not others_hold(run, uid, team)


def part(run, uid, team):
    """Те, що людина здає зараз, — як окремий рейс: лише її нездані точки й витрати. Хто здає останнім, тому дістається
    й усе, що лишилось нічиїм (точки поруч без відмітки, відмітки власника). Сума всіх частин дорівнює рейсу."""
    last = is_last(run, uid, team)
    stops = [s for s in run["stops"] if (not s.get("status") and last) or
             (s.get("status") and not s["status"].get("h") and (last or s["status"].get("by") == uid))]
    spent = [x for x in run.get("expenses") or [] if not x.get("h") and (last or x.get("by") == uid)]
    return dict(run, stops=stops, expenses=spent), last


def hand_over(run, uid, team):
    """Здача каси однією людиною. Повертає (частина-рейс, чи це остання здача, номер здачі)."""
    sub, last = part(run, uid, team)
    n = len(run.get("handovers") or []) + 1
    t = totals(sub)
    for s in sub["stops"]:
        if s.get("status"):
            s["status"]["h"] = n
    for x in sub["expenses"]:
        x["h"] = n
    run.setdefault("handovers", []).append({"n": n, "by": uid, "ts": datetime.now().isoformat(timespec="seconds"),
                                            "cash": t["cash"], "spent": t["spent"], "hand": t["hand"], "last": last})
    return sub, last, n


def done_for(run, uid) -> bool:
    """Рейс ще відкритий (напарник не здав свою касу), але для цієї людини він скінчився: свою вона здала,
    точок без відмітки немає."""
    return any(h.get("by") == uid for h in run.get("handovers") or []) and not open_stops(run) and not holds(run, uid)


def my_totals(run, uid, team):
    """Підсумок для екрана здачі каси однієї людини: гроші — лише її нездані, точки без відмітки — по всьому рейсу."""
    sub, last = part(run, uid, team)
    t = totals(sub)
    mine = sum(1 for s in sub["stops"] if s.get("status")) + len(sub["expenses"])
    t.update(left=len(open_stops(run)), stops=len(route(run)), last=last, mine=mine,
             can=last or (len(team) > 1 and mine > 0),            # в екіпажі своє можна здати й тоді, коли точки ще лишились
             given=round(sum(h["hand"] for h in run.get("handovers") or [] if h.get("by") == uid), 2))
    return t


# ---------- рахунок кожному водієві (власник 03.12) ----------
# «Той, хто взяв цю точку, здав цю точку, — на того вона і лягає: штуки, гроші і так далі». Без «навпіл»: усе, що
# зроблено на точці, зараховується тому, хто її відмітив. Власникові потрібен рахунок по кожному водієві — скільки
# точок, скільки ящиків заніс, скільки грошей і скільки боргів зібрав, — щоб далі будувати на цьому показники.

BOX_MAX = 200


def final_by(run):
    """Хто здав останню касу рейсу (йому зараховуються відмітки не з екіпажу). None — рейс іще не закрито."""
    hs = run.get("handovers") or []
    return hs[-1].get("by") if hs and hs[-1].get("last") else None


def box_firms():
    """Фірми, де ящики рахуються на точках. Власник 03.12: «зараз на одній фірмі запустимо, я тестую» — це Проф;
    у Белки ящики поки пишуть від руки, одним числом у звіті за день. Перелік — змінною REYS_BOX_FIRMS."""
    return {x.strip() for x in os.environ.get("REYS_BOX_FIRMS", "pk").split(",") if x.strip()}


def counts_boxes(run) -> bool:
    return bool(run.get("demo") or run.get("snap")) or (run.get("firm") or "pk") in box_firms()


def carries(st) -> bool:
    """На точку сьогодні їде товар (є що заносити) — тоді на ній питаємо ящики."""
    return bool(riding(st))


def box_default(st) -> int:
    """Скільки ящиків ставимо, якщо водій не міняв: число з путівки 1С, коли склад його заповнив, інакше один."""
    if not carries(st):
        return 0
    plan = int(round(st.get("boxes_plan") or 0))
    return plan if 0 < plan <= BOX_MAX else 1


def set_boxes(st, n=None, auto=True):
    """Ящики, занесені на точку. Товар не залишив або нічого не віз — нуль; фірма, де ящики пишуть від руки (auto=False), —
    теж нуль. Кидає ValueError з текстом для водія."""
    s = st["status"]
    if not auto or not carries(st) or s.get("kind") == "back":
        s["boxes"] = 0
        return 0
    if n in (None, ""):
        n = box_default(st)
    try:
        n = int(str(n).strip())
    except (TypeError, ValueError):
        raise ValueError("Ящики: потрібне число") from None
    if not 0 <= n <= BOX_MAX:
        raise ValueError(f"Ящики: число від 0 до {BOX_MAX}")
    s["boxes"] = n
    return n


def tally(run, uid, team):
    """Що зараховано людині в цьому рейсі: точки, ящики, зібрані гроші й окремо борги (скільки треба було і скільки взяв).
    Точка — того, хто її відмітив; відмітки не з екіпажу — тому, хто здав останню касу."""
    closer, auto = final_by(run), counts_boxes(run)
    t = {"points": 0, "boxes": 0, "cash": 0.0, "cash_due": 0.0, "debt_cash": 0.0, "debt_due": 0.0}
    for st in run["stops"]:
        s = st.get("status")
        if not s or not (s.get("by") == uid or (s.get("by") not in team and closer == uid)):
            continue
        old = [a for a in s.get("alloc") or [] if a.get("old")]
        t["points"] += 1
        t["boxes"] += s["boxes"] if "boxes" in s else (0 if s.get("kind") == "back" or not auto else box_default(st))
        t["cash"] += s.get("cash") or 0
        t["cash_due"] += s.get("due") or 0
        t["debt_cash"] += sum(a.get("paid") or 0 for a in old)
        t["debt_due"] += s["debt"] if "debt" in s else sum(a.get("of") or 0 for a in old)
    return {k: round(v, 2) for k, v in t.items()}


def clean(name) -> str:
    """Ім'я з 1С без зайвих пробілів: «Прізвище  Ім'я » → «Прізвище Ім'я»."""
    return " ".join((name or "").split())


def _uniq(names):
    out, seen = [], set()
    for n in map(clean, names):
        if n and n.casefold() not in seen:
            seen.add(n.casefold())
            out.append(n)
    return out


def managers(st):
    """Усі менеджери точки: спершу чиї накладні їдуть сьогодні, далі решта сьогоднішніх, борги, недавні продажі.
    Салон часто ведуть двоє (манікюр і волосся) — водієві потрібен той, чий товар."""
    ride = riding(st)
    return _uniq([i.get("manager", "") for i in ride] + [i.get("manager", "") for i in st["inv"]]
                 + [d.get("manager", "") for d in (st.get("debts") or [])]
                 + list(st.get("recent_mgrs") or []) + [st.get("manager", "")])


def debt_managers(st):
    """Кому дзвонити через борг: менеджери неоплачених накладних; якщо невідомо — усі менеджери точки."""
    return _uniq(d.get("manager", "") for d in debts(st)) or managers(st)


def has_marks(run) -> bool:
    """У рейсі вже щось записано: відмітка на точці, проблема з товаром або витрата. Такий рейс не можна загубити."""
    return bool(run.get("expenses")) or any(s["status"] or s["probs"] for s in run["stops"])


def prob_txt(p) -> str:
    """Проблема з товаром одним рядком, зі значком: «🙅 клієнт відмовився: Шампунь × 2»."""
    return f"{PROBLEM_ICONS.get(p['kind'], '⚠️')} {PROBLEMS.get(p['kind'], p['kind'])}: {p['item']}{qty_txt(p)}"
