"""Звіт менеджеру після рейсу (рішення власника 27.11: «після маршруту інформація від водія йде менеджеру —
що доставилось, що забралося, що ні і чому»). Кожен менеджер бачить лише своїх клієнтів:
сьогоднішні накладні й борги, де він менеджер. Поки власник не сказав «запускай» — приклад іде лише йому."""
from datetime import date
from html import escape as h

from . import engine as e
from . import store, view

DAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]


def _mine(st, mgr):
    ride = [i for i in e.riding(st) if e.clean(i.get("manager")) == mgr]
    debts = [d for d in e.debts(st) if e.clean(d.get("manager")) == mgr]
    return ride, debts


def _row(st, ride, debts):
    """(розділ, html, забрано, належало) для однієї точки з погляду менеджера."""
    s = st["status"] or {}
    refs = {i["ref"] for i in ride} | {d["ref"] for d in debts}
    cut = {p["ref"]: p["credit"] for p in e.payable(st)}       # забране з минулих накладних гасить частину належного
    back = round(sum(cut.get(r, 0) for r in refs), 2)
    owe = round(sum(i["sum"] for i in ride if "BO" not in i["tags"]) + sum(d["sum"] for d in debts) - back, 2)
    got = round(sum(a["paid"] for a in s.get("alloc", []) if a["ref"] in refs), 2)
    name = f"<b>{h(st['name'])}</b>"
    probs = [p for p in st.get("probs", []) if p["inv"] in {i["no"] for i in ride} or p["inv"] == "—"]
    extra = "".join(f"\n{e.PROBLEM_ICONS.get(p['kind'], '⚠️')} {h(e.PROBLEMS.get(p['kind'], p['kind']))}: {h(p['item'])}"
                    + (f" × {p['qty']}" if p.get("qty") else "") + (f" (−{e.money(p['cut'])})" if p["cut"] else "")
                    for p in probs)
    if back:
        extra += f"\n↩️ забрано товар з минулих накладних: −{e.money(back)}"
    kind = s.get("kind")
    if kind == "given" or (owe < 0.01 and ride):
        return "free", f"{name}\nвіддав товар, без оплати{extra}", got, owe
    if got >= owe - 0.005 and got > 0:
        return "paid", f"{name}  <b>{e.money(got)}</b>{extra}", got, owe
    if got > 0:
        return "part", f"{name}\nвзяв <b>{e.money(got)}</b> з {e.money(owe)} · лишилось {e.money(owe - got)}{extra}", got, owe
    if kind == "back":
        return "back", f"{name} · {e.money(owe)}\n{h(s.get('text', ''))}{extra}", got, owe
    return "none", f"{name} · {e.money(owe)}\n{h(s.get('text', ''))}{extra}", got, owe


SECTIONS = [("paid", "✅", "Забрав гроші"), ("part", "🟡", "Частково"), ("none", "🚫", "Без грошей"),
            ("back", "↩️", "Товар не залишив"), ("free", "⚪", "Без оплати (за домовленістю)")]


def build_parts(run, title="", drivers=""):
    """{менеджер: (шапка у два-три рядки, [(підпис кнопки, розділ)])} — подробиці розгортаються кнопками."""
    by, nophone = {}, {}
    loaded = any(st.get("phones") for st in run["stops"])           # телефони взагалі читались із 1С
    for st in run["stops"]:
        # рішення власника 27.11: у клієнта немає телефону в 1С — менеджер має його внести
        if loaded and "phones" in st and not st["phones"] and st.get("where") in ("route", "debt"):
            ms = {e.clean(i.get("manager")) for i in st.get("inv", [])} | {e.clean(st.get("manager"))}
            for m in sorted(filter(None, ms)):
                nophone.setdefault(m, []).append(st["name"])
        if not st.get("status"):
            continue
        mgrs = {e.clean(i.get("manager")) for i in e.riding(st)} | {e.clean(d.get("manager")) for d in e.debts(st)}
        for m in sorted(filter(None, mgrs)):
            ride, debts = _mine(st, m)
            if ride or debts:
                by.setdefault(m, []).append(_row(st, ride, debts))
    d = run.get("day", "")
    try:
        dd = date.fromisoformat(d)
        day = f"{DAYS[dd.weekday()]} {dd:%d.%m}"
    except ValueError:
        day = d
    people, out = store.people(), {}
    for m in nophone:                                               # менеджер лише з цим розділом теж отримує звіт
        by.setdefault(m, [])
    for m, rows in by.items():
        v = view.mgr_view(m, people)
        got = round(sum(r[2] for r in rows), 2)
        left = round(sum(r[3] - r[2] for r in rows if r[0] in ("part", "none", "back")), 2)
        head = "\n".join([
            f"🚚 <b>Рейс · {h(day)}</b>" + (f" · {h(title)}" if title else "") + (f" · водій: {h(drivers)}" if drivers else ""),
            f"{h(v['label'])} · твої клієнти: <b>{len(rows)}</b>",
            f"💰 Забрано <b>{e.money(got)}</b>" + (f" · 🔴 Не забрано <b>{e.money(left)}</b>" if left > 0.005 else "")])
        parts = []
        for k, ico, cap in SECTIONS:
            items = [r[1] for r in rows if r[0] == k]
            if items:
                parts.append((f"{ico} {cap.split(' (')[0]} · {len(items)}",
                              f"{ico} <b>{cap} — {len(items)}</b>\n<blockquote>" + "\n\n".join(items) + "</blockquote>"))
        if nophone.get(m):
            parts.append((f"📵 Нема телефону · {len(nophone[m])}",
                          f"📵 <b>Нема телефону клієнта — внеси в 1С: {len(nophone[m])}</b>\n<blockquote>"
                          + "\n".join(h(n) for n in nophone[m]) + "</blockquote>"))
        out[m] = (head, parts)
    return out


def build(run, title="", drivers=""):
    """{менеджер: html} — те саме одним текстом (для перевірок і місць без кнопок)."""
    return {m: "\n\n".join([head] + [body for _, body in parts])
            for m, (head, parts) in build_parts(run, title, drivers).items()}
