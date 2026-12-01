"""«Їде повернення» — складу одразу, а не після здачі каси (рішення власника 28.11).

Щойно водій відмітив, що товар повертається (клієнт відмовився, пошкоджено, не той товар, або точку не здано й товар
не залишив), модуль викликає функцію бота on_return(evt). Скасував відмітку — та сама функція з kind="cancel" і тим
самим id. Куди це йде далі (бот складу) — вирішує бот; збій там рейсу не зупиняє."""
import asyncio
import inspect
import logging

from . import daily, engine, store

log = logging.getLogger("reys")
ON_RETURN = None                         # функція бота: async або звичайна, приймає словник події
KINDS = ("refuse", "dmg", "wrong")       # товар їде назад на склад; «не вистачає» — нічого не їде


def _fire(evt):
    if not ON_RETURN:
        return

    async def run():
        try:
            out = ON_RETURN(evt)
            if inspect.isawaitable(out):
                await out
        except Exception as e:           # склад недоступний — це не причина зупиняти водія
            log.warning("reys: про повернення складу не повідомлено (%s): %s", evt.get("id"), e)
    try:
        task = asyncio.get_running_loop().create_task(run())
    except RuntimeError:
        return
    daily.TASKS.add(task)
    task.add_done_callback(daily.TASKS.discard)


ON_NOLOAD = None                         # функція бота: склад погодив накладну, а в машину її не поклав


def noload(uid, run_id, run, st, invs, next_day, trial=False, cancel=False):
    """Водій відмітив «товару нема в машині» (або скасував). Склад дізнається одразу; збій складу водія не зупиняє."""
    if not ON_NOLOAD or not invs:
        return
    evt = dict(_base(uid, run_id, run, st, trial), id=f"{run_id}:nl:{invs[0]['ref']}",
               kind="noload_cancel" if cancel else "noload", client_ref=st.get("key", ""), next_day=str(next_day),
               items=[{"inv_no": i["no"], "inv_ref": i["ref"], "sum": i["sum"]} for i in invs])

    async def run_hook():
        try:
            out = ON_NOLOAD(evt)
            if inspect.isawaitable(out):
                await out
        except Exception as e:
            log.warning("reys: про «товару нема в машині» складу не повідомлено (%s): %s", evt["id"], e)
    try:
        task = asyncio.get_running_loop().create_task(run_hook())
    except RuntimeError:
        return
    daily.TASKS.add(task)
    task.add_done_callback(daily.TASKS.discard)


ON_DISPUTE = None                        # функція бота: стара накладна, клієнт не платить — рядок менеджерові


def dispute(uid, run_id, run, st, invs, note="", trial=False, cancel=False):
    """Водій відмітив «не платить / розбирається з менеджером» на старій накладній (або скасував).
    Одна подія на менеджера: бот шле її менеджерові цієї накладної. Складу це не йде — товар давно віддано."""
    if not ON_DISPUTE or not invs:
        return
    groups = {}
    for i in invs:
        groups.setdefault(engine.clean(i.get("manager", "")), []).append(i)
    for mgr, part in groups.items():
        evt = dict(_base(uid, run_id, run, st, trial), id=f"{run_id}:od:{part[0]['ref']}",
                   kind="old_unpaid_cancel" if cancel else "old_unpaid", client_ref=st.get("key", ""), manager=mgr,
                   note=note, items=[{"inv_no": i["no"], "inv_ref": i["ref"], "sum": i["sum"], "date": i.get("date", "")}
                                     for i in part])

        async def run_hook(evt=evt):
            try:
                out = ON_DISPUTE(evt)
                if inspect.isawaitable(out):
                    await out
            except Exception as e:
                log.warning("reys: про стару накладну менеджерові не повідомлено (%s): %s", evt["id"], e)
        try:
            task = asyncio.get_running_loop().create_task(run_hook())
        except RuntimeError:
            return
        daily.TASKS.add(task)
        task.add_done_callback(daily.TASKS.discard)


def _base(uid, run_id, run, st, trial):
    title = "Навчальний рейс" if run.get("demo") else (run.get("title") or f"Рейс {run.get('day', '')}")
    return {"ts": store.now(), "driver": store.known_people().get(uid) or str(uid), "run_title": title,
            "client": st["name"], "test": 1 if (run.get("demo") or run.get("snap") or trial) else 0,
            "firm": run.get("firm") or "pk"}                    # чия це накладна: складу Профа йде лише pk


def sync(uid, run_id, run, st, trial=False):
    """Викликати перед записом рейсу після будь-якої відмітки на точці: шле те, про що склад іще не знає."""
    if not ON_RETURN:
        return
    by_no = {i["no"]: i for i in st.get("inv", [])}
    groups = {}
    for p in st.get("probs", []):
        if p["kind"] in KINDS and not p.get("ret"):
            groups.setdefault((p["kind"], p["inv"]), []).append(p)
    for (kind, no), ps in groups.items():
        inv = by_no.get(no)
        eid = store.log(run_id, uid, "return", stop=st["name"], inv=no, kind=kind, n=len(ps))
        evt = dict(_base(uid, run_id, run, st, trial), id=f"{run_id}:{eid}", kind=kind, inv_no=no,
                   inv_ref=inv["ref"] if inv else None, note="",
                   items=[{"name": p["item"], "qty": p.get("qty") or None, "sum": p.get("cut") or 0} for p in ps])
        for p in ps:
            p["ret"] = evt["id"]
        _fire(evt)
    s = st.get("status")
    if s and s.get("kind") == "back" and not s.get("ret"):         # точку не здано, товар їде назад увесь
        ride = engine.riding(st)
        if ride:
            eid = store.log(run_id, uid, "return", stop=st["name"], inv=", ".join(i["no"] for i in ride), kind="back")
            s["ret"] = f"{run_id}:{eid}"
            _fire(dict(_base(uid, run_id, run, st, trial), id=s["ret"], kind="back",
                       inv_no=", ".join(i["no"] for i in ride), inv_ref=ride[0]["ref"], inv_refs=[i["ref"] for i in ride],
                       note=s.get("text", ""),
                       items=[{"name": f"накладна № {i['no']}", "qty": None, "sum": i["sum"]} for i in ride]))


def cancel(uid, run_id, run, st, trial=False):
    """Викликати перед «Виправити»: якщо склад уже чекає повернення з цієї точки — сказати, що воно скасоване."""
    s = st.get("status") or {}
    if ON_RETURN and s.get("ret"):
        store.log(run_id, uid, "return", stop=st["name"], kind="cancel", was=s["ret"])
        _fire(dict(_base(uid, run_id, run, st, trial), id=s["ret"], kind="cancel", inv_no="", inv_ref=None,
                   note="водій виправив відмітку", items=[]))
