"""Зв'язок зі складом (власник 29.11). Склад бачить «маршрут на день», начальник складу його погоджує, водій їде
за погодженим списком. Дві сторони одного ключа (SKLAD_INTERNAL_KEY — лежить у налаштуваннях обох служб):

- склад питає в «Рейсу» пропозицію:  GET /internal/route_proposal?date=РРРР-ММ-ДД&firm=pk|bk
- «Рейс» питає в складу погоджене:   GET SKLAD_ROUTE_URL?date=…&firm=…  → {approved, approved_by, approved_at,
                                                                           clients[{client_ref, name, inv_refs[]}]}
Поки склад не погодив (або мовчить) — водій бачить путівку як є. Усе тільки читає 1С."""
import hmac
import logging
import os
import time
from datetime import date, datetime, timedelta

import aiohttp
from aiohttp import web

from . import build, clock, onec, tail
from .tags import CHECK_TEXT, delivery_date, short_comment, tags_of

log = logging.getLogger("reys")
ROUTE_URL = "http://127.0.0.1:8189/internal/route"
TTL = 120                    # секунд тримаємо зібрану пропозицію: збирати її — це десятки запитів до 1С
MADE: dict = {}              # (фірма, день) → (коли, пропозиція)
SEEN: dict = {}              # (фірма, день) → (коли, погоджене чи None)


def key() -> str:
    return os.environ.get("SKLAD_INTERNAL_KEY", "")


def same(a: str, b: str) -> bool:
    """Чи збігається ключ складу (порівняння без витоку часу). Для внутрішніх адрес модуля."""
    return _same(a, b)


def _same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def _inv(i):
    out = {"ref": i["ref"], "no": i["no"], "sum": i["sum"], "date": i.get("date", ""), "tags": list(i.get("tags") or []),
           "comment": i.get("comment", ""), "deliver": i.get("deliver", "")}
    if i.get("check"):                                             # начальник складу має глянути сам: «св + дата»
        out.update(check=i["check"], check_text=CHECK_TEXT.get(i["check"], i["check"]))
    return out


# ---------- пропозиція складу ----------

async def proposal(day: date):
    """Усе, що «Рейс» знає про цей день у поточній фірмі: точки з путівок (route), борги з путівок без доставки (debt),
    перенесені на цей день (moved) і виписані після друку міської путівки (after_print). Самовивіз лишається в списку
    зі своєю позначкою — склад покаже його окремо."""
    from . import handlers as hd, web as app
    stops, have, sheets, city_print = [], set(), [], None
    for s in await app.day_sheets(day):
        run, printed, ride = await hd.load_sheet(s["Ref_Key"], light=True)
        if ride != day:
            continue                                               # вечірня путівка на завтра — не цього дня
        tail.remember(run)                                         # відкладені з неї згадаємо у їхній день
        sheets.append({"ref": s["Ref_Key"], "no": run.get("sheet_no", ""), "title": run.get("title", ""),
                       "printed": printed.isoformat(timespec="minutes")})
        if tail.is_city(run.get("where")):
            city_print = max(city_print or printed, printed)
        for st in run["stops"]:
            have |= {i["ref"] for i in st["inv"]}
            stops.append({"key": st["key"], "client_ref": st["key"], "name": st["name"], "addr": st.get("addr", ""), "manager": st.get("manager", ""),
                          "inv": [_inv(i) for i in st["inv"]], "debt": st.get("sheet_debt", 0.0), "debts": st.get("debts"),
                          "why": "debt" if st.get("where") == "debt" else "route", "sheet": s["Ref_Key"],
                          "where": run.get("where") or ""})                     # напрямок путівки — склад ділить маршрут (Іван 01.12)
    done, _ = tail.past(hd.trial_ids())                            # уже довезене вдруге не пропонуємо
    extra = [dict(it, why="moved") for it in tail.waits_for(day) if it["ref"] not in have and it["ref"] not in done]
    have |= {it["ref"] for it in extra}
    try:                                                           # перенесені, про які путівки не розповіли, — із заявок
        for it in await tail.postponed(day, have):
            tail.wait(it, day, it["tail_from"])                    # щоб рейс потім дописав її як перенесену
            extra.append(dict(it, why="moved", due=day.isoformat()))
            have.add(it["ref"])
    except onec.OneCError as e:
        log.warning("reys: пропозиція складу — перенесені із заявок не прочитано: %s", e)
    try:                                                           # після друку — лише місто: обласне поїде своєю путівкою
        end = min(datetime.now(hd.TZ).replace(tzinfo=None), datetime.combine(day, datetime.max.time()).replace(microsecond=0))
        start = await tail.prev_city_print(city_print or end)
        if end > start:
            extra += [dict(it, why="after_print") for it in await tail.fresh(start, end, day, have)]
    except onec.OneCError as e:
        log.warning("reys: пропозиція складу — накладні після друку не прочитано: %s", e)
    for it in extra:                                              # стара накладна вже сидить у боргу клієнта з путівки —
        if (it.get("date") or "9999") >= day.isoformat():          # не показуємо ті самі гроші двічі
            continue
        for st in stops:
            if st["key"] == it["key"] and st["why"] == "debt" and not st["inv"] and st["debt"] >= it["sum"] - 0.011:
                st["debt"] = round(max(0.0, st["debt"] - it["sum"]), 2)
                break
    stops = [st for st in stops if not (st["why"] == "debt" and not st["inv"] and st["debt"] < 10)]
    by = {}
    for it in extra:
        st = by.setdefault(it["key"], {"key": it["key"], "client_ref": it["key"], "name": it["name"], "addr": it.get("addr", ""),
                                       "manager": it.get("manager", ""), "inv": [], "debt": 0.0, "debts": None,
                                       "why": it["why"], "sheet": "", "where": "Суми · місто"})
        # жива вада 04.12: перенесені «на п'ятницю» в п'ятницю склад мав дописувати сам — і не дописав. Тепер перенесена
        # саме на цей день стоїть у списку вже з галочкою (checked): склад знімає зайве, а не шукає, що додати.
        # «св + дата» лишається без галочки — це вирішує начальник складу.
        tick = it["why"] == "moved" and it.get("due") == day.isoformat() and not it.get("check")
        st["inv"].append(dict(_inv(it), why=it["why"], checked=tick, **{"from": it.get("tail_from", "")}))
        st["checked"] = bool(st.get("checked") or tick)
    stops += list(by.values())
    same = {}
    for st in stops:                                              # різні клієнти з однаковою назвою (жива вада 04.12) —
        same.setdefault(" ".join(st["name"].split()).casefold(), set()).add(st["key"])     # у списку складу їх не розрізнити
    for st in stops:
        if len(same[" ".join(st["name"].split()).casefold()]) > 1:
            hint = st.get("addr") or st.get("manager") or ""
            st["name_raw"] = st["name"]
            if hint:
                st["name"] = f"{st['name']} · {hint}"
    return {"sheets": sheets, "stops": stops}


def _reply(data, status=200):
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})


async def http_proposal(request: web.Request):
    """Тільки для служби складу на цьому ж сервері: ключ у заголовку, і запит не має приходити через зовнішній проксі."""
    if not key():
        return _reply({"ok": False, "msg": "зв'язок зі складом не налаштовано"}, 503)
    if any(h in request.headers for h in ("X-Forwarded-For", "X-Forwarded-Host", "X-Real-IP", "Forwarded", "Via")):
        raise web.HTTPNotFound()
    if not _same(request.headers.get("X-Sklad-Key", ""), key()):
        return _reply({"ok": False, "msg": "ключ не підходить"}, 403)
    firm = request.query.get("firm", "")
    try:
        day = date.fromisoformat(request.query.get("date", ""))
    except ValueError:
        day = None
    if firm not in onec.FIRMS or not day or abs((day - clock.today()).days) > 14:
        return _reply({"ok": False, "msg": "потрібні date=РРРР-ММ-ДД (не далі двох тижнів) і firm=pk|bk"}, 400)
    if not onec.configured(firm):
        return _reply({"ok": False, "msg": f"базу 1С «{onec.FIRMS[firm]}» не підключено"}, 503)
    at, got = MADE.get((firm, day), (0, None))
    if got is None or time.time() - at > TTL:
        try:
            with onec.use(firm):
                got = await proposal(day)
        except onec.OneCError as e:
            return _reply({"ok": False, "msg": f"1С: {e}"}, 502)
        except Exception:
            log.exception("reys: пропозиція складу (%s, %s)", firm, day)
            return _reply({"ok": False, "msg": "пропозицію не зібрано"}, 500)
        MADE[(firm, day)] = (time.time(), got)
    return _reply(dict(got, ok=True, date=day.isoformat(), firm=firm))


# ---------- погоджений список ----------

async def approved(day, firm=None):
    """Погоджений складом список на день або None (не погоджено, склад мовчить, зв'язок не налаштовано)."""
    firm = firm or onec.firm()
    if not key():
        return None
    at, got = SEEN.get((firm, str(day)), (0, None))
    if time.time() - at < 60:
        return got
    got = None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as s:
            async with s.get(os.environ.get("SKLAD_ROUTE_URL") or ROUTE_URL, params={"date": str(day), "firm": firm},
                             headers={"X-Sklad-Key": key()}) as r:
                data = await r.json(content_type=None) if r.status == 200 else None
        if isinstance(data, dict) and data.get("approved") is True and isinstance(data.get("clients"), list):
            got = data
    except (aiohttp.ClientError, TimeoutError, ValueError) as e:      # склад мовчить — їдемо за путівкою
        log.info("reys: склад не відповів про погоджений маршрут: %s", e)
    SEEN[(firm, str(day))] = (time.time(), got)
    return got


async def fetch_items(refs, ride: date):
    """Накладні, яких немає в путівці, а склад їх погодив: читаємо з 1С самі накладні, клієнтів і коментарі заявок."""
    from . import handlers as hd
    docs = await onec.by_keys(tail.REAL, refs, "Ref_Key,Number,Date,СуммаДокумента,Контрагент_Key,Агент_Key,Posted,DeletionMark")
    docs = [d for d in docs if d.get("Posted", True) and not d.get("DeletionMark")]
    if not docs:
        return []
    cards = {c["Ref_Key"]: c for c in await onec.by_keys("Catalog_Контрагенты", {d["Контрагент_Key"] for d in docs},
                                                         "Ref_Key,Description")}
    first, last = min(d["Date"] for d in docs), max(d["Date"] for d in docs)
    orders = await onec.by_keys(
        "Document_ЗаказПокупателя", {d["Контрагент_Key"] for d in docs}, "Date,Комментарий,СуммаДокумента,Контрагент_Key",
        field="Контрагент_Key",
        extra=f"Date ge datetime'{(datetime.fromisoformat(first[:19]) - timedelta(days=10)).date().isoformat()}T00:00:00' "
              f"and Date le datetime'{last[:19]}' and Posted eq true")
    order_of = build.match_orders(docs, orders)
    agents = await hd.agent_names({d.get("Агент_Key") for d in docs})
    out = []
    for d in docs:
        comment = (order_of.get(d["Ref_Key"]) or {}).get("Комментарий", "")
        name, addr = build.split_name(cards.get(d["Контрагент_Key"], {}).get("Description", "Клієнт без назви"))
        out.append({"ref": d["Ref_Key"], "no": build.short_no(d["Number"]), "sum": round(d["СуммаДокумента"], 2),
                    "date": d["Date"][:10], "key": d["Контрагент_Key"], "name": name, "addr": addr,
                    "manager": agents.get(d.get("Агент_Key"), ""), "comment": short_comment(comment),
                    "tags": sorted(tags_of(comment) - {"DATE"}), "tail": "new", "tail_from": d["Date"][:10]})
    return out


def run_dir(where, dirs):
    """Ключ напрямку рейсу за назвою путівки («Ромни · Недригайлів» → «Ромни»; «Суми · місто» → «Суми»). Склад дає мапу міст."""
    if not isinstance(dirs, dict) or not where:
        return ""
    first = str(where).split(" · ")[0].strip()
    if first.startswith("Суми"):
        return "Суми"
    for k, cities in dirs.items():
        if first == k or first in (cities or []):
            return k
    return ""


async def apply(run, appr, live=False):
    """Робить рейс таким, як погодив склад: їдуть рівно погоджені накладні. Зайві з путівки стають «склад сьогодні
    не відвантажує», погоджені поза путівкою (перенесені, виписані після друку) дописуються. Повертає додане.
    Якщо список порожній або в ньому немає жодної знайомої накладної — нічого не чіпаємо: краще путівка, ніж порожній рейс.
    live — рейс уже відкритий (склад погодив або змінив список після виїзду): відмічених точок не чіпаємо й точок
    не прибираємо, щоб у водія нічого не зсунулось; те, що склад повернув у список, знову їде."""
    mine = run_dir(run.get("where"), appr.get("dirs"))          # Іван 01.12: міські не їдуть у Ромни, Шостка не змішується з Ромнами
    allow = {str(r) for c in appr.get("clients") or [] if isinstance(c, dict)
             if not mine or not c.get("dir") or c.get("dir") == mine for r in (c.get("inv_refs") or [])}
    have = {i["ref"] for s in run["stops"] for i in s["inv"]}
    missing = allow - have
    items = [it for it in tail.waits_for(run["day"]) if it["ref"] in missing]
    rest = missing - {it["ref"] for it in items}
    if rest:
        try:
            items += await fetch_items(rest, date.fromisoformat(run["day"]))
        except onec.OneCError as e:
            log.warning("reys: погоджені поза путівкою накладні не прочитано: %s", e)
    if not (allow & have) and not items:
        log.warning("reys: погоджений список складу не збігається з путівкою %s — їдемо за путівкою", run.get("sheet_no"))
        return []
    held = freed = 0
    for st in run["stops"]:
        if live and st.get("status"):                              # уже відмічено водієм — гроші й товар пораховано
            continue
        for inv in st["inv"]:
            tg = set(inv["tags"])
            if inv["ref"] in allow:
                if "DATE" in tg:                                   # менеджер писав «пізніше», а склад погодив на сьогодні
                    tg.discard("DATE")
                    inv["deliver"] = ""
                if str(inv.get("check") or "").startswith("sv_"):  # «св + дата / везти», і склад сказав: везти
                    tg.discard("SV")
                if "HOLD" in tg:                                   # склад передумав: накладна знову їде
                    tg.discard("HOLD")
                    freed += 1
            elif not tg & {"SV", "NP", "DATE", "HOLD", "NOLOAD", "DISPUTE"}:     # «нема в машині» відмітив водій — не чіпаємо
                tg.add("HOLD")
                held += 1
            inv["tags"] = sorted(tg)
        build.classify(st)
    added = tail.add(run, items)
    if tail.is_city(run.get("where")):
        # Жива вада 04.12: накладна, перенесена на сьогодні, якої склад не погодив, у рейс не потрапляла взагалі — у водія
        # лишався тільки рядок боргу на її суму, і він шукав доставку, якої «немає». Тепер вона є в точці клієнта з позначкою
        # «склад сьогодні не відвантажує», а з боргу її суму прибрано: за товар, якого не привезли, грошей не просимо.
        from . import handlers as hd
        done, _ = tail.past(hd.trial_ids())
        now_have = {i["ref"] for s in run["stops"] for i in s["inv"]}
        left = [dict(it, tags=sorted(set(it.get("tags") or []) | ({"HOLD"} if not set(it.get("tags") or []) & {"SV", "NP"} else set())))
                for it in tail.waits_for(run["day"]) if it["ref"] not in allow and it["ref"] not in now_have and it["ref"] not in done]
        held += len(tail.add(run, left))
    if not live:
        run["stops"] = [s for s in run["stops"] if s.get("where") != "none"]
    was = run.get("approved") or {}
    run["approved"] = {"by": str(appr.get("approved_by") or "")[:60], "at": str(appr.get("approved_at") or "")[:25],
                       "held": held + (was.get("held", 0) - freed if live else 0),
                       "added": len(added) + (was.get("added", 0) if live else 0)}
    if live:
        run["_resync"] = {"added": len(added), "held": held, "freed": freed}
    return added


# ---------- склад змінив погоджене після виїзду ----------

async def refresh(day, firm, bot=None):
    """Перечитує погоджений список і доводить до нього ВЖЕ ВІДКРИТІ рейси цієї фірми на цей день: дописує погоджене
    поза путівкою, знімає й ставить «склад сьогодні не відвантажує». Відмічених точок не чіпає. Екіпаж дістає одне
    повідомлення. Повертає [{run, sheet, added, held, freed}] — по рядку на рейс, у якому щось змінилось."""
    from . import handlers as hd
    from . import store
    SEEN.pop((firm, str(day)), None)                               # питаємо склад наново, а не хвилинну пам'ять
    with onec.use(firm):
        appr = await approved(day, firm)
        if not appr:
            return []
        with store.db() as c:
            ids = [(r["id"], r["tg_id"]) for r in c.execute(
                "SELECT id, tg_id FROM reys_runs WHERE status='open' AND COALESCE(firm, 'pk')=? AND day=? ORDER BY id", (firm, str(day)))]
        out = []
        for run_id, owner in ids:
            got = None
            for _ in range(3):                                     # водій міг щось відмітити, поки ми питали 1С
                run = store.get(run_id)
                if not run or run.get("demo") or run.get("snap"):
                    break
                added = await apply(run, appr, live=True)
                got = run.pop("_resync", None)
                if not got or not (got["added"] or got["held"] or got["freed"]):
                    got = None
                    break
                if added:
                    try:
                        await hd.load_phones(run)
                    except Exception as e:
                        log.info("reys: телефони доданих точок не взято: %s", e)
                try:
                    store.save(run_id, run)
                    break
                except store.Stale:
                    got = None
            if not got:
                continue
            store.log(run_id, 0, "sklad", **got, invoices=[x["no"] for x in added])
            out.append(dict(got, run=run_id, sheet=run.get("sheet_no", "")))
            if bot and owner not in hd.trial_ids():
                bits = ([f"додалось: {got['added']}"] if got["added"] else []) + \
                       ([f"знову їде: {got['freed']}"] if got["freed"] else []) + \
                       ([f"не відвантажує: {got['held']}"] if got["held"] else [])
                names = ", ".join(sorted({x["name"] for x in added}))
                for t in store.crew(run.get("sheet_ref", "")) or [owner]:
                    try:
                        hd.sent(await bot.send_message(t, "📦 <b>Склад оновив рейс</b> · " + ", ".join(bits) +
                                                       (f"\n{tail.h(names)}" if names else ""), parse_mode="HTML"))
                    except Exception as e:
                        log.warning("reys: про зміну складу не повідомлено %s: %s", t, e)
        return out


async def http_refresh(request: web.Request):
    """POST /internal/route_refresh?date=&firm= — служба складу кличе це, коли погоджене змінилось після виїзду."""
    if not key():
        return _reply({"ok": False, "msg": "зв'язок зі складом не налаштовано"}, 503)
    if any(h in request.headers for h in ("X-Forwarded-For", "X-Forwarded-Host", "X-Real-IP", "Forwarded", "Via")):
        raise web.HTTPNotFound()
    if not _same(request.headers.get("X-Sklad-Key", ""), key()):
        return _reply({"ok": False, "msg": "ключ не підходить"}, 403)
    firm = request.query.get("firm", "")
    try:
        day = date.fromisoformat(request.query.get("date", ""))
    except ValueError:
        day = None
    if firm not in onec.FIRMS or not day or abs((day - clock.today()).days) > 14:
        return _reply({"ok": False, "msg": "потрібні date=РРРР-ММ-ДД (не далі двох тижнів) і firm=pk|bk"}, 400)
    try:
        from .web import STATE
        got = await refresh(day, firm, STATE.get("bot"))
    except onec.OneCError as e:
        return _reply({"ok": False, "msg": f"1С: {e}"}, 502)
    except Exception:
        log.exception("reys: оновлення відкритих рейсів (%s, %s)", firm, day)
        return _reply({"ok": False, "msg": "рейси не оновлено"}, 500)
    return _reply({"ok": True, "date": day.isoformat(), "firm": firm, "runs": got})
