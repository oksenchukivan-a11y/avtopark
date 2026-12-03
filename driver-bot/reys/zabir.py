"""«Забрати товар з минулих накладних» (власник 01.12 і 02.12, картка №176; основу написав чат «Бот складу»).
Водій на точці забирає товар, якого сьогодні не везли: лак із накладної минулого тижня, обмін тощо.
Товар обирається з номенклатури останніх накладних цього клієнта (1С), кількість — не більше, ніж було.
Фото обовʼязкове. Позначка: «погоджено коментарем менеджера», «менеджер погодив по телефону» або
«не погоджено — клієнт віддав сам». Непогоджене видно складу й власнику окремо — щоб відслідковувати.
Сума забраного (кількість × ціна рядка тієї накладної) зменшує «до сплати» на точці, щоб каса сходилась.
У 1С нічого не пишемо (рішення 29.11): склад приймає товар на екрані «товар назад»."""
import base64
import logging
import os
import re
import time
from datetime import date, timedelta

from . import build, clock, onec, returns, store

log = logging.getLogger("reys")
REAL = "Document_РеализацияТоваровУслуг"
DAYS = 90                    # за скільки днів показуємо накладні клієнта
MAX_INV = 8                  # і не більше стількох останніх накладних
PHOTO_MAX = 1_200_000
WORDS = re.compile(r"забер|забир|забрат|поверн|поверт|обмін|обмен|возвр|заміна|замін", re.I)
AGREED = {"comment": "погоджено: коментар менеджера", "mgr": "погоджено: менеджер по телефону",
          "no": "НЕ ПОГОДЖЕНО — клієнт віддав сам"}
_CACHE: dict = {}            # клієнт → (коли, позиції); тримаємо 10 хв і не більше CACHE_MAX клієнтів
CACHE_MAX = 300


class Bad(Exception):
    """Відмова, яку показуємо водієві як є."""


def photo_dir() -> str:
    """Тека фото забраного товару — поруч із базою бота (або REYS_ZABIR_DIR)."""
    return os.environ.get("REYS_ZABIR_DIR") or os.path.join(os.path.dirname(os.path.abspath(store.DB_PATH)), "zabir")


def asks(st) -> str:
    """Коментар менеджера, у якому він сам просить щось забрати («забрати лак», «обмін») — це вже погодження."""
    for inv in st.get("inv") or []:
        c = inv.get("comment") or ""
        if WORDS.search(c):
            return c
    return ""


def _remember(key, out):
    _CACHE[key] = (time.time(), out)
    if len(_CACHE) > CACHE_MAX:                          # найстаріші записи — геть: память не росте без межі
        for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:len(_CACHE) - CACHE_MAX]:
            _CACHE.pop(k, None)


async def items_of(st):
    """Позиції останніх накладних клієнта: [{id, no, date, name, qty, price, nk, ref, mgr}]. id — «накладна:рядок»,
    тож позицію не сплутати, навіть якщо список між показом і записом оновився."""
    key = st.get("key") or ""
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    if key.startswith("demo"):
        out = [dict(id="demo-a:1", no="1625", date="2026-11-30", name="Gemely MAX Color № 031", qty=2, price=135.0, nk="demo-1", mgr="Менеджер"),
               dict(id="demo-a:2", no="1625", date="2026-11-30", name="Окисник 6 % 1 л", qty=1, price=240.0, nk="demo-2", mgr="Менеджер"),
               dict(id="demo-b:1", no="1588", date="2026-11-23", name="Шампунь 1 л", qty=3, price=320.0, nk="demo-3", mgr="Менеджер")]
    elif not onec.configured():
        raise onec.OneCError("товари клієнта зʼявляться, коли бот матиме звʼязок з 1С")
    else:
        since = (clock.today() - timedelta(days=DAYS)).isoformat()
        # спершу лише шапки накладних — вони легкі; рядки товарів читаємо тільки для кількох останніх
        heads = await onec.call("query", object=REAL, top=200, select="Ref_Key,Number,Date,Агент_Key",
                                filter=f"Контрагент_Key eq guid'{key}' and Posted eq true and Date ge datetime'{since}T00:00:00'")
        today = {i.get("ref") for i in st.get("inv") or []}
        heads = sorted([d for d in heads if d["Ref_Key"] not in today], key=lambda d: d["Date"], reverse=True)[:MAX_INV]
        rows = {d["Ref_Key"]: d.get("Товары") or [] for d in await onec.by_keys(REAL, {d["Ref_Key"] for d in heads},
                                                                               "Ref_Key,Товары", n=2)} if heads else {}
        names = {r["Ref_Key"]: r["Description"] for r in await onec.by_keys(
            "Catalog_Номенклатура", {x["Номенклатура_Key"] for lines in rows.values() for x in lines}, "Ref_Key,Description")}
        from . import handlers as hd
        agents = await hd.agent_names({d.get("Агент_Key") for d in heads}) if heads else {}
        out = []
        for d in heads:
            for n, x in enumerate(rows.get(d["Ref_Key"], []), 1):
                q = x.get("Количество") or 0
                if q <= 0:
                    continue
                out.append(dict(id=f"{d['Ref_Key']}:{x.get('LineNumber') or n}", no=build.short_no(d["Number"]),
                                date=d["Date"][:10], name=names.get(x["Номенклатура_Key"], "позиція"), qty=q,
                                price=round((x.get("Сумма") or 0) / q, 2), nk=x["Номенклатура_Key"], ref=d["Ref_Key"],
                                mgr=agents.get(d.get("Агент_Key"), "")))
    _remember(key, out)
    return out


def _photo(pid, b64):
    try:
        raw = base64.b64decode((b64 or "").split(",")[-1], validate=True)
    except (ValueError, TypeError, AttributeError):
        raise Bad("Фото не прочиталось. Зроби ще раз.") from None
    if len(raw) < 2000 or len(raw) > PHOTO_MAX or raw[:3] != b"\xff\xd8\xff":
        raise Bad("Фото не прочиталось. Зроби ще раз.")
    os.makedirs(photo_dir(), exist_ok=True)
    with open(os.path.join(photo_dir(), pid + ".jpg"), "wb") as f:
        f.write(raw)


def credit(st) -> float:
    """На скільки забране зменшує «до сплати» на точці."""
    return round(sum(p.get("sum") or 0 for t in st.get("zabir") or [] for p in t.get("items") or []), 2)


async def take(uid, run_id, run, st, a, trial):
    its = {x["id"]: x for x in await items_of(st)}
    rows = a.get("rows") if isinstance(a.get("rows"), list) else []
    free = " ".join(str(a.get("free") or "").split())[:120]
    picked, seen = [], set()
    for r in rows[:50]:
        try:
            x, q = its[str(r.get("id"))], float(r.get("qty"))
        except (TypeError, ValueError, KeyError, AttributeError):
            raise Bad("Позицію не знайдено. Відкрий список заново.") from None
        if x["id"] in seen:
            raise Bad("Позиція позначена двічі")
        seen.add(x["id"])
        if not 0 < q <= x["qty"]:
            raise Bad(f"«{x['name']}»: у накладній було {x['qty']:g} шт")
        picked.append(dict(name=x["name"], qty=q, sum=round(q * x["price"], 2), nk=x["nk"], inv_no=x["no"],
                           inv_ref=x.get("ref"), inv_date=x["date"], mgr=x.get("mgr", "")))
    if free:
        try:
            fq = max(1.0, min(99.0, float(a.get("free_qty") or 1)))
        except (TypeError, ValueError):
            fq = 1.0
        picked.append(dict(name=free + " (нема в накладних — склад упізнає)", qty=fq, sum=0, nk="", inv_no="", mgr=""))
    if not picked:
        raise Bad("Познач, що забрав")
    note = asks(st)
    agreed = "comment" if note else a.get("agreed")
    if agreed not in AGREED:
        raise Bad("Познач: менеджер погодив чи ні")
    pid = f"{run_id}-{int(time.time())}-{len(st.get('zabir') or [])}"
    _photo(pid, a.get("photo"))
    eid = store.log(run_id, uid, "zabir", stop=st["name"], n=len(picked), agreed=agreed,
                    sum=round(sum(p["sum"] for p in picked), 2))
    got = dict(id=f"{run_id}:z{eid}", ts=store.now(), by=uid, items=picked, agreed=agreed, photo=pid, note=note)
    st.setdefault("zabir", []).append(got)
    invs = sorted({p["inv_no"] for p in picked if p["inv_no"]})
    returns._fire(dict(
        returns._base(uid, run_id, run, st, trial), id=got["id"], kind="old", client_ref=st.get("key", ""),
        inv_no=", ".join(invs), inv_ref=next((p.get("inv_ref") for p in picked if p.get("inv_ref")), None),
        agreed=agreed, agreed_t=AGREED[agreed], photo=pid, mgr=next((p["mgr"] for p in picked if p["mgr"]), ""),
        note=(f"коментар менеджера: «{note}»" if note else ""), sum=round(sum(p["sum"] for p in picked), 2),
        items=[dict(name=p["name"], qty=p["qty"], sum=p["sum"], nk=p["nk"], inv_no=p["inv_no"]) for p in picked]))
    return got


def undo(uid, run_id, run, st, tid, trial):
    takes = st.get("zabir") or []
    t = next((x for x in takes if x["id"] == tid), None)
    if not t:
        raise Bad("Вже скасовано")
    takes.remove(t)
    store.log(run_id, uid, "zabir_undo", stop=st["name"], was=tid)
    returns._fire(dict(returns._base(uid, run_id, run, st, trial), id=tid, kind="cancel", inv_no="", inv_ref=None,
                       note="водій скасував «забрав»", items=[]))


def view(st):
    return [dict(id=t["id"], agreed=t["agreed"], agreed_t=AGREED[t["agreed"]], n=len(t["items"]),
                 sum=round(sum(p.get("sum") or 0 for p in t["items"]), 2),
                 names=[f"{p['name']} × {p['qty']:g}" for p in t["items"]][:6]) for t in st.get("zabir") or []]
