"""Гроші рейсу для бухгалтерії (рішення власника 30.11): після кожної справжньої здачі каси кладемо файл, з якого
в 1С створюються непроведені касові ордери — по одному на клієнта; бухгалтер їх лише проводить. Сам «Рейс» у 1С
нічого не пише: він тільки складає файл і каже боту, де той лежить.

Файл: <тека бази>/kasa/<день>_run<номер>_<фірма>.json (тека — REYS_KASA_DIR, якщо задана). В екіпажі кожен здає
свою касу — тоді файлів кілька: …_p1.json, …_p2.json, у кожному лише свої точки. Пробні, навчальні рейси
й знімки файла не дають."""
import asyncio
import inspect
import json
import logging
import os
from datetime import datetime, timezone

from . import daily, engine, onec, store

log = logging.getLogger("reys")
ON_CLOSED = None                 # функція бота: on_cash_closed(шлях до файла), звичайна або async


def folder() -> str:
    return os.environ.get("REYS_KASA_DIR") or os.path.join(os.path.dirname(os.path.abspath(store.DB_PATH)), "kasa")


def _utc(ts) -> str:
    """Час відмітки зберігається місцевим часом сервера — віддаємо в UTC."""
    try:
        return datetime.fromisoformat(str(ts)).astimezone(timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return ""


def build(run_id, run, team, by=None, part=0, last=True):
    """Словник для файла. Розподіл готівки по накладних (alloc) — рівно той, що записано в момент відмітки:
    бухгалтеру треба знати, яку накладну закрито, особливо коли гроші дали не всі."""
    names = store.known_people()
    pays, acct = [], []
    for st in run["stops"]:
        s = st.get("status")
        if not s:
            continue
        if s.get("cash", 0) > 0.005:
            # забране з минулих накладних (№176) зменшує належне: full — сума накладної, credit — скільки погашено товаром,
            # of — скільки лишалось грошима. Рядки, погашені товаром повністю, теж тут — із paid 0.
            alloc = [{"no": a["no"], "ref": a.get("ref", ""), "paid": a["paid"], "of": a["of"], "old": bool(a.get("old")),
                      "full": a.get("full", a["of"]), "credit": a.get("credit", 0.0),
                      "closed": a["paid"] >= a["of"] - 0.005,
                      # борг із путівки, який не встигли розкласти по накладних з 1С, — бухгалтер розносить сам
                      **({"unsplit": True} if not a.get("ref") else {})}
                     for a in s.get("alloc") or [] if a.get("paid", 0) > 0.005 or a.get("credit", 0) > 0.005]
            pays.append({"client_ref": st.get("key", ""), "client": st["name"], "cash": round(s["cash"], 2), "kind": s["kind"],
                         "due": round(s.get("due", 0.0), 2), "alloc": alloc,
                         "inv": [{"no": i["no"], "ref": i["ref"], "sum": i["sum"]} for i in engine.riding(st)],
                         "by": names.get(s.get("by")) or str(s.get("by") or ""), "by_id": s.get("by"),
                         "ts_utc": _utc(s.get("ts")), "text": s.get("text", "")})
        elif s.get("reason") == "acct":
            acct.append({"client": st["name"], "client_ref": st.get("key", ""), "due": round(s.get("due", 0.0), 2)})
    t = engine.totals(run)
    return {"run": run_id, "firm": run.get("firm") or onec.firm(), "day": run.get("day", ""),
            "sheet_ref": run.get("sheet_ref", ""), "sheet_no": run.get("sheet_no", ""),
            "closed_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "crew": [names.get(t_id) or str(t_id) for t_id in team], "crew_ids": list(team),
            # власник 02.12: в екіпажі кожен здає свою касу. handed_by — хто здав саме ці гроші; part — номер здачі
            # в рейсі (0 — рейс здано одним файлом, як раніше); last — чи ця здача закрила рейс. У файлі лише точки й
            # витрати цієї здачі: сума файлів рейсу дорівнює касі рейсу, двічі нічого не потрапляє.
            "handed_by": names.get(by) or str(by or ""), "handed_by_id": by, "part": part, "last": bool(last),
            "payments": pays, "to_account": acct, "total_cash": round(sum(p["cash"] for p in pays), 2),
            # товар, забраний у клієнтів з минулих накладних: на ці суми менше готівки; у 1С це повернення, не каса
            "goods_back": [{"client": st["name"], "client_ref": st.get("key", ""), "id": t["id"], "agreed": t["agreed"],
                            "by": names.get(t.get("by")) or str(t.get("by") or ""), "by_id": t.get("by"),      # хто записав «забрав»
                            "ts_utc": _utc(t.get("ts")),
                            "sum": round(sum(p.get("sum") or 0 for p in t["items"]), 2), "photo": t.get("photo", ""),
                            "items": [{"name": p["name"], "qty": p["qty"], "sum": p["sum"], "inv_no": p.get("inv_no", ""),
                                       "inv_ref": p.get("inv_ref") or "", "nk": p.get("nk", "")} for p in t["items"]]}
                           for st in run["stops"] for t in st.get("zabir") or []],
            # старі накладні, за які клієнт не платить і розбирається менеджер: каси по них немає
            "old_unpaid": [{k: r[k] for k in ("stop", "client_ref", "no", "ref", "sum", "date", "manager", "note")}
                           for r in engine.old_rows(run) if r["state"] == "dispute"],
            "expenses": [{"kind": x.get("kind", ""), "sum": x["sum"]} for x in run.get("expenses") or []],
            "spent": t["spent"], "hand": t["hand"]}


def write(run_id, run, team, trial=False, by=None, part=0, last=True):
    """Кладе файл здачі каси й кличе on_cash_closed. Повертає шлях або None (пробний рейс, збій запису).
    Збій тут касу не скасовує: вона вже здана."""
    if trial or run.get("demo") or run.get("snap"):
        return None
    try:
        data = build(run_id, run, team, by, part, last)
        os.makedirs(folder(), exist_ok=True)
        path = os.path.join(folder(), f"{data['day']}_run{run_id}_{data['firm']}{f'_p{part}' if part else ''}.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)                                   # файл з'являється одразу цілим
    except Exception:
        log.exception("reys: файл каси рейсу %s не записано", run_id)
        return None
    if ON_CLOSED:
        async def hook():
            try:
                out = ON_CLOSED(path)
                if inspect.isawaitable(out):
                    await out
            except Exception as e:
                log.warning("reys: on_cash_closed (%s): %s", path, e)
        try:
            task = asyncio.get_running_loop().create_task(hook())
            daily.TASKS.add(task)
            task.add_done_callback(daily.TASKS.discard)
        except RuntimeError:
            pass
    return path
