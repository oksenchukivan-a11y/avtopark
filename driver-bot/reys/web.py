"""Застосунок рейсу всередині Telegram: маленький веб-сервер у тому самому процесі, що й бот.

Сторінка сама даних не містить. Кожен запит несе підпис Telegram (initData); сервер перевіряє його
ключем бота і пускає тільки тестувальників. Слухає лише локальну адресу — назовні його віддає Caddy.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shlex
import time
from datetime import datetime
from urllib.parse import parse_qsl

from aiohttp import web

from . import build, daily, engine, fold, kasa, onec, rating, returns, sklad, store, tail, ui, view, zabir
from . import handlers as hd

log = logging.getLogger("reys.web")
MAX_AGE = 36 * 3600          # застосунок можуть тримати відкритим увесь рейс
STATE = {"bot": None, "runner": None, "secret": b"", "tail": None}
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.html")


SHEETS: dict = {}            # список путівок дня з 1С: {день: (коли прочитано, рядки)}
SHEETS_TTL = 60              # секунд: меню відкривають часто, а нова путівка з'являється двічі на день
HITS: dict = {}              # хто скільки запитів зробив за останню хвилину
RATE = 40                    # запитів на людину за хвилину: на точку йде 2–6 запитів, швидше ніж точка за 10 с не буває


def hours(uid=None):
    """Робочі години з REYS_HOURS. Формат як у сторожа бота: «9-18» для всіх або свій графік
    кожному — «111=8-17,222=9-19»; можна й разом: «9-18,111=8-17». Не розібралось — 9–18."""
    common, own = None, None
    for part in os.environ.get("REYS_HOURS", "").split(","):
        m = re.fullmatch(r"\s*(?:(\d+)\s*=)?\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", part)
        if not m or not 0 <= int(m.group(2)) < int(m.group(3)) <= 24:
            continue
        span = (int(m.group(2)), int(m.group(3)))
        if m.group(1) is None:
            common = span
        elif uid is not None and int(m.group(1)) == uid:
            own = span
    if own or common:
        return own or common
    try:                                    # графік дня тижня веде бот (рання обласна — з 5–7 ранку)
        from reys_hours import day_hours
        a, b = day_hours()
        return (int(a), int(b)) if 0 <= int(a) < int(b) <= 24 else (9, 18)
    except Exception:
        return 9, 18


def working(uid, now: datetime = None) -> bool:
    if uid == hd.ADMIN:
        return True
    a, b = hours(uid)
    return a <= (now or datetime.now(hd.TZ)).hour < b


def too_fast(uid, now: float = None) -> bool:
    now = now or time.time()
    q = [t for t in HITS.get(uid, []) if now - t < 60]
    q.append(now)
    HITS[uid] = q
    return len(q) > RATE


class Bad(Exception):
    """Помилка, яку показуємо людині як є."""


def url() -> str:
    return os.environ.get("REYS_WEB_URL", "").strip()


def launch_url() -> str:
    """Адреса для кнопки: з міткою версії сторінки, щоб Telegram не відкривав застарілу копію."""
    try:
        v = int(os.path.getmtime(PAGE))
    except OSError:
        v = 0
    return url() + ("&" if "?" in url() else "?") + f"v={v}"


def secret_for(token: str) -> bytes:
    return hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()


def check_init(init: str, secret: bytes, now: float = None):
    """Перевіряє підпис Telegram. Повертає (id, ім'я) або None."""
    if not init or not secret or len(init) > 4096:
        return None
    pairs = dict(parse_qsl(init, keep_blank_values=True))
    got = pairs.pop("hash", "")
    line = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    want = hmac.new(secret, line.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, got):
        return None
    try:
        if abs((now or time.time()) - int(pairs.get("auth_date", "0"))) > MAX_AGE:
            return None
        user = json.loads(pairs.get("user", "{}"))
        return int(user["id"]), " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)
    except (ValueError, KeyError, TypeError):
        return None


# ---------- дії ----------

def _run(uid):
    run_id, run = store.open_run(uid)
    if not run:
        raise Bad("Рейс не відкрито")
    return run_id, run


def _put(run_id, run, a, field):
    """Те, що прочитали з 1С, дописуємо у свіжу копію рейсу: поки чекали, напарник міг відмітити точку."""
    i = int(a.get("i"))
    fresh = store.get(run_id)
    if fresh and i < len(fresh["stops"]) and fresh["stops"][i].get(field) is None:
        fresh["stops"][i][field] = run["stops"][i][field]
        store.save(run_id, fresh)


def _stop(run, a, free=False, look=False):
    try:
        i = int(a.get("i"))
        st = run["stops"][i] if i >= 0 else None
    except (TypeError, ValueError, IndexError):
        st = None
    if st is None:
        raise Bad("Список змінився, відкрий рейс заново")
    if engine.handed(st) and not look:                   # гроші цієї точки вже здано — виправляти нема чого
        raise Bad("Цю точку вже здано в касі")
    if free and st["status"]:
        raise Bad("Точку вже відмічено")
    return st


def _money(v):
    try:
        v = round(float(str(v).replace(" ", "").replace(" ", "").replace(",", ".")), 2)
    except ValueError:
        v = 0
    if not 0 < v < 1_000_000:
        raise Bad("Потрібна сума цифрами, наприклад 2500")
    return v


async def day_sheets(day, quick=False):
    """Путівки дня. Щоб меню не чекало 1С на кожен дотик: хвилину віддаємо прочитане,
    а коли власник складає екіпаж (quick) — прочитане будь-якої давності."""
    key = (onec.firm(), day)                               # у кожної фірми свої путівки
    at, rows = SHEETS.get(key, (0, None))
    if rows is None or not (quick or time.time() - at < SHEETS_TTL):
        rows = await hd.list_sheets(day)
        for k in [k for k in SHEETS if k[0] == key[0]]:
            del SHEETS[k]
        SHEETS[key] = (time.time(), rows)
    return rows


async def menu(uid, day=None, quick=False):
    """Що ця людина може відкрити. Власник бачить усі путівки дня і складає екіпаж (один-двоє водіїв);
    водій — тільки ті, де він в екіпажі. Знімки — лише власникові, навчальний рейс — усім."""
    day = day or hd.today()
    admin = uid == hd.ADMIN
    sheets, note = [], ""
    names, own, done = store.known_people(), store.crews(), store.closed_refs(ignore=hd.trial_ids())
    if not admin:
        done = done | store.handed_refs(uid)                      # свою касу здав — путівка для нього закрита
    if onec.configured():
        try:
            seen = []
            for s in await day_sheets(day, quick):
                team = own.get(s["Ref_Key"], [])
                if admin or (s["Ref_Key"] not in done and hd.may_take(uid, s["Ref_Key"], team)):   # Іван 01.12: водій сам обирає напрямок; здану не показуємо
                    seen.append((s, team))
            labels = await asyncio.gather(*(hd.sheet_label(s) for s, _ in seen))   # назви — разом, а не по черзі
            for (s, team), (name, sub) in zip(seen, labels):
                ref = s["Ref_Key"]
                row = {"id": "1c:" + ref, "title": name, "sub": sub,
                       "mates": [names.get(t, str(t)) for t in team if t != uid]}    # з ким їдеш
                if not admin:                             # своя чи ще ні; зі своєї можна вийти до першої відмітки
                    row.update(mine=uid in team, leave=uid in team and not hd.leave_block(uid, ref))
                if admin:
                    row.update(crew=team, who=" + ".join(names.get(t, str(t)) for t in team), done=ref in done)
                sheets.append(row)
            if not sheets:
                note = f"За {day:%d.%m} путівок у 1С ще немає." if admin else f"За {day:%d.%m} вільних путівок ще немає."
        except onec.OneCError as e:
            note = f"1С не відповідає: {e}"
    if admin:
        sheets += [{"id": "sn:" + stem, "title": title} for stem, title in hd.snapshots()]
    run_id, run = store.open_run(uid)
    out = {"sheets": sheets, "note": note, "locked": bool(run and engine.has_marks(run) and not admin),
           "demo": os.environ.get("REYS_DEMO") == "1"}      # кнопка навчального рейсу — лише коли його ввімкнено для всіх
    out["rating"] = rating.view(uid) is not None                  # є що показати — в меню з'являється кнопка «Рейтинг»
    if len(firms()) > 1:                                          # два склади — дві плашки з числом незакритих точок
        out["firms"] = [await firm_card(uid, f, day) for f in firms()]
    if admin:
        out["people"] = [{"id": t, "name": names.get(t, str(t))} for t in sorted(hd.TESTERS) if t != hd.ADMIN]
        out["crew_max"] = hd.CREW_MAX
    return out


def firms():
    """Фірми, чиї бази підключено. Одна — водій бачить усе як раніше; дві — «Маршрут Профа» і «Маршрут Белки»."""
    return [f for f in onec.FIRMS if onec.configured(f)]


async def firm_card(uid, firm, day):
    """Плашка фірми в меню: скільки точок ще не закрито. Є відкритий рейс — рахуємо в ньому, немає — у закріплених путівках."""
    with onec.use(firm):
        run_id, run = store.open_run(uid)
        card = {"f": firm, "name": onec.FIRMS[firm], "open": bool(run), "left": 0, "sheets": 0, "closed": 0}
        if run:
            card["left"] = len(engine.open_stops(run))
            return card
        try:
            own, done = store.crews(), store.closed_refs(ignore=hd.trial_ids()) | store.handed_refs(uid)
            every = [s for s in await day_sheets(day, quick=True) if uid == hd.ADMIN or hd.may_take(uid, s["Ref_Key"], own.get(s["Ref_Key"], []))]
            mine = [s for s in every if s["Ref_Key"] not in done]
            card["closed"] = len(every) - len(mine)                       # по скількох путівках касу вже здано
            for s in mine:
                await hd.sheet_label(s)                                   # кладе кількість точок у пам'ять, якщо ще не рахували
                card["left"] += (store.title(s["Ref_Key"], max_age_min=360) or ("", 0))[1]
            card["sheets"] = len(mine)
        except onec.OneCError as e:
            card["err"] = str(e)[:80]
        return card


async def a_state(uid, a):
    run_id, run = store.open_run(uid)
    return {} if run else {"menu": await menu(uid)}


async def a_menu(uid, a):
    return {"menu": await menu(uid)}


async def a_assign(uid, a):
    """Власник складає екіпаж путівки: to — водій, on — додати чи зняти (to = 0 — зняти всіх).
    У екіпажі один або двоє; рейс у них спільний, а каса й звіт за день — у кожного свої (власник 02.12)."""
    what, on = str(a.get("id", "")), a.get("on", True)
    try:
        to = int(a.get("to") or 0)
    except (TypeError, ValueError):
        to = -1
    if uid != hd.ADMIN or not what.startswith("1c:") or not re.fullmatch(r"[0-9a-f-]{36}", what[3:]):
        raise Bad("Закріплювати путівки може тільки власник")
    ref = what[3:]
    team = store.crew(ref)
    if to and on is not False:                                    # додати в екіпаж
        if to not in hd.TESTERS or to == hd.ADMIN:
            raise Bad("Такої людини в списку рейсу немає")
        if to not in team:
            if len(team) >= hd.CREW_MAX:
                raise Bad("В екіпажі вже двоє. Спершу зніми когось.")
            if store.taken_by(ref, set(team) | {to} | hd.trial_ids()):
                raise Bad("Цю путівку вже відкрив інший водій")
            store.crew_add(ref, to, uid)
        store.crew_on(ref, to)                                    # власник закріпив — заборону «зняв власник» знято
    else:                                                         # зняти одного або всіх
        gone = [to] if to else list(team)
        rid, by, run = store.sheet_run(ref)
        if rid and engine.has_marks(run) and set(gone) & set(team):
            raise Bad("Рейс уже в роботі: у ньому є відмітки. Екіпаж зміниш після здачі каси.")
        if rid and by in gone:
            store.drop(rid)                                       # порожній рейс знятого водія більше нічий
        for t in gone:
            store.crew_del(ref, t)
            store.crew_off(ref, t, uid)                           # знятий власником сам цю путівку вже не візьме
    hd.act(uid, f"assign:{to}")
    return {"menu": await menu(uid, quick=True)}


async def a_start(uid, a):
    """Водій, що сам узяв путівку (01.12), закріплюється за нею лише коли рейс справді відкрився. Якщо відкрити
    не вийшло — у нього свій рейс із грошима, 1С не відповіла, путівку вже здано — закріплення знімаємо: інакше він
    займав би місце в чужому екіпажі й ділив би з ним навпіл рейс, якого не їхав."""
    took = []
    try:
        out = await _start(uid, a, took)
    except BaseException:
        for ref in took:
            store.crew_del(ref, uid)
        raise
    if took:
        hd.act(uid, "self_assign")
    return out


async def _start(uid, a, took):
    what, admin = str(a.get("id", "")), uid == hd.ADMIN
    if what == "demo":
        if not hd.demo_allowed(uid):
            raise Bad("Навчального рейсу більше немає — відкривай свою путівку в «Маршрутах»")
        run = build.demo_run(hd.today())
    elif what.startswith("sn:") and admin:
        run = hd.load_snapshot(what[3:])
    elif what.startswith("1c:") and re.fullmatch(r"[0-9a-f-]{36}", what[3:]):
        if not admin and uid not in store.crew(what[3:]) and what[3:] not in store.closed_refs(ignore=hd.trial_ids()) \
                and hd.may_take(uid, what[3:]):
            mates = store.crew(what[3:])
            if mates and a.get("pair") is not True:        # путівку вже взяв інший: спершу питаємо «їдеш удвох?»
                names = store.known_people()
                return {"ask_pair": {"id": what, "names": [names.get(t, str(t)) for t in mates]}}
            store.crew_add(what[3:], uid, uid)             # Іван 01.12: водій обрав путівку сам — закріплюємо за ним
            took.append(what[3:])
        if not hd.may_open(uid, what[3:]):                 # перевіряємо до 1С: чужу путівку навіть не читаємо
            raise Bad("Цю путівку за тобою не закріплено")
        if not admin and store.sheet_run(what[3:])[0]:     # напарник уже відкрив — у 1С вдруге не ходимо
            try:
                if hd.guard_start(uid, {"sheet_ref": what[3:]}):
                    return {}
            except hd.Refused as e:
                raise Bad(str(e)) from None
        run = await hd.load_run(what[3:])
    else:
        raise Bad("Не знаю такої путівки")
    try:
        if hd.guard_start(uid, run, force=a.get("force") is True):
            return {}                                       # цей рейс уже відкрито — нічого не скидаємо
    except hd.Refused as e:
        raise Bad(str(e)) from None
    if daily.enabled() and not run.get("demo") and not run.get("snap") and not run.get("vehicles"):
        cars = daily.cars_today(uid, real=True)           # авто вже названо в рейсі іншої фірми — вдруге не питаємо
        if cars:
            run["vehicles"] = cars
    run_id = store.create(uid, run)
    store.log(run_id, uid, "start", sheet=run["sheet_no"], stops=len(engine.route(run)), via="app")
    return {}


async def a_leave(uid, a):
    """Водій виходить з путівки, яку взяв сам чи випадково (02.12): поки в рейсі немає його відміток і грошей."""
    what = str(a.get("id", ""))
    if uid == hd.ADMIN or not what.startswith("1c:") or not re.fullmatch(r"[0-9a-f-]{36}", what[3:]):
        raise Bad("Не знаю такої путівки")
    ref = what[3:]
    if uid not in store.crew(ref):
        raise Bad("Ти не в екіпажі цієї путівки")
    why = hd.leave_block(uid, ref)
    if why:
        raise Bad(why)
    rid, by, run = store.sheet_run(ref)
    if rid and by == uid:
        store.drop(rid)                                    # порожній рейс того, хто вийшов, більше нічий
    store.crew_del(ref, uid)
    hd.act(uid, "self_leave")
    return {"menu": await menu(uid, quick=True)}


async def a_open(uid, a):
    run_id, run = _run(uid)
    st = _stop(run, a, look=True)
    if st["debts"] is None:
        await hd.load_debts(st)
        if st["debts"] is not None:
            _put(run_id, run, a, "debts")
    return {}


def _quick(fn, name):
    async def act(uid, a):
        run_id, run = _run(uid)
        st = _stop(run, a, free=True)
        fn(st, uid)
        store.log(run_id, uid, name, stop=st["name"], cash=st["status"]["cash"])
        store.save(run_id, run)
        return {}
    return act


async def a_pick(uid, a):
    run_id, run = _run(uid)
    st = _stop(run, a, free=True)
    pay = engine.payable(st)
    try:
        ks = sorted({int(k) for k in a.get("ks") or []})
    except (TypeError, ValueError):
        ks = []
    if not ks or ks[0] < 0 or ks[-1] >= len(pay):
        raise Bad("Вибери хоча б одну накладну")
    engine.pay(st, uid, [(pay[k]["ref"], pay[k]["sum"]) for k in ks], note="окремі накладні")
    store.log(run_id, uid, "part", stop=st["name"], cash=st["status"]["cash"])
    store.save(run_id, run)
    return {}


async def a_amount(uid, a):
    run_id, run = _run(uid)
    st = _stop(run, a, free=True)
    engine.pay_amount(st, uid, _money(a.get("sum")))
    store.log(run_id, uid, "amount", stop=st["name"], cash=st["status"]["cash"])
    store.save(run_id, run)
    return {}


async def a_none(uid, a):
    run_id, run = _run(uid)
    st = _stop(run, a, free=True)
    reason, left = a.get("reason"), a.get("left")
    if reason not in engine.REASONS:
        raise Bad("Вибери причину")
    debtor = reason in engine.LEAVE and engine.debt_due(st) > 0.5 and bool(engine.riding(st))
    if debtor:
        if not isinstance(left, bool):
            raise Bad("У клієнта борг: спершу набери менеджера")
        engine.mark_none(st, uid, reason, left=left)
        st["status"]["text"] = engine.REASONS[reason] + " · " + ("менеджер дозволив залишити" if left else "товар не залишив")
        store.log(run_id, uid, "debtor", stop=st["name"], manager=", ".join(engine.debt_managers(st)), left=left)
    else:
        engine.mark_none(st, uid, reason, left=reason != "closed")
        store.log(run_id, uid, "none", stop=st["name"], reason=reason)
    returns.sync(uid, run_id, run, st, trial=uid in hd.trial_ids())      # товар не залишив — складу одразу
    store.save(run_id, run)
    return {}


async def a_noload(uid, a):
    """Водій (живий рейс 30.11): «у путівці вони є, а по факту ми їх не веземо — товару в нас немає». Склад погодив
    накладну, але в машину не поклав. Вона стає «не їде сьогодні», точка не висить, власник і склад дізнаються,
    а накладна сама потрапить у пропозицію наступного дня. Це не повернення і не «не забрав гроші»."""
    run_id, run = _run(uid)
    st = _stop(run, a, free=True)
    riding = engine.riding(st)
    riding = [i for i in riding if not engine.is_old(i, run.get("day"))]      # старі — лише оплата, товару за ними не шукаємо
    want = {str(r) for r in a["refs"]} if isinstance(a.get("refs"), list) else {i["ref"] for i in riding}
    picked = [i for i in riding if i["ref"] in want]
    if not picked:
        raise Bad("Познач накладні, яких немає в машині")
    trial = bool(run.get("demo") or run.get("snap") or uid in hd.trial_ids())
    nxt = tail.next_workday(run["day"])
    for inv in picked:
        if not trial:                                    # пробний рейс у завтрашню пропозицію нічого не кладе
            tail.wait(tail._item(st, inv, "back", run["day"]), nxt, run["day"])
        inv["tags"] = sorted(set(inv["tags"]) | {"NOLOAD"})
    build.classify(st)
    total = round(sum(i["sum"] for i in picked), 2)
    store.log(run_id, uid, "noload", stop=st["name"], invoices=[i["no"] for i in picked], sum=total)
    returns.noload(uid, run_id, run, st, picked, nxt, trial=trial)
    store.save(run_id, run)
    bot = STATE["bot"]
    if bot and hd.ADMIN and not trial:
        try:
            who = store.known_people().get(uid) or str(uid)
            nos = ", ".join("№ " + i["no"] for i in picked)
            await bot.send_message(hd.ADMIN, f"📦 <b>Товару нема в машині</b> · {ui.h(view.run_view(run)['title'])}\n"
                                             f"{ui.h(st['name'])}: {nos} · {engine.money(total)}\n{ui.h(who)} · "
                                             f"перенесено на {nxt:%d.%m}", parse_mode="HTML")
        except Exception as e:
            log.warning("reys: про «товару нема в машині» власникові не повідомлено: %s", e)
    return {"n": len(picked)}


async def a_noload_undo(uid, a):
    """Товар знайшовся: накладна повертається в рейс."""
    run_id, run = _run(uid)
    st = _stop(run, a, free=True)
    back = [i for i in st["inv"] if "NOLOAD" in i["tags"] and (not a.get("ref") or i["ref"] == str(a.get("ref")))]
    if not back:
        raise Bad("Тут немає накладних з позначкою «нема в машині»")
    trial = bool(run.get("demo") or run.get("snap") or uid in hd.trial_ids())
    for inv in back:
        inv["tags"] = sorted(set(inv["tags"]) - {"NOLOAD"})
        if not trial:
            tail.unwait(inv["ref"])
    build.classify(st)
    store.log(run_id, uid, "noload_undo", stop=st["name"], invoices=[i["no"] for i in back])
    returns.noload(uid, run_id, run, st, back, run["day"], trial=trial, cancel=True)
    store.save(run_id, run)
    return {"n": len(back)}


async def a_dispute(uid, a):
    """Власник 01.12: менеджер ставить у маршрут накладну, товар за якою віддали тижні тому, а клієнт каже
    «не платитиму, розбирайтесь». Це не «товару нема в машині»: накладна не переноситься й складу не йде —
    одразу йде менеджеру цієї накладної та власникові, а в підсумку рейсу лишається в старих неоплачених."""
    run_id, run = _run(uid)
    st = _stop(run, a, free=True)
    stale = [i for i in engine.riding(st) if engine.is_old(i, run.get("day"))]
    want = {str(r) for r in a["refs"]} if isinstance(a.get("refs"), list) else {i["ref"] for i in stale}
    picked = [i for i in stale if i["ref"] in want]
    if not picked:
        raise Bad("Це лише для старих накладних — познач, за яку клієнт не платить")
    note = " ".join(str(a.get("note") or "").split())[:500]
    trial = bool(run.get("demo") or run.get("snap") or uid in hd.trial_ids())
    for inv in picked:
        inv["tags"] = sorted(set(inv["tags"]) | {"DISPUTE"})
        inv["dispute"] = {"note": note, "by": uid, "ts": store.now()}
    build.classify(st)
    total = round(sum(i["sum"] for i in picked), 2)
    store.log(run_id, uid, "old_unpaid", stop=st["name"], invoices=[i["no"] for i in picked], sum=total, note=note)
    returns.dispute(uid, run_id, run, st, picked, note, trial=trial)
    store.save(run_id, run)
    bot = STATE["bot"]
    if bot and hd.ADMIN and not trial:
        try:
            who = store.known_people().get(uid) or str(uid)
            rows = "\n".join(f"№ {ui.h(i['no'])} від {ui.dm(i.get('date', ''))} · {engine.money(i['sum'])}"
                             + (f" · {ui.h(engine.clean(i.get('manager', '')))}" if i.get("manager") else "") for i in picked)
            await bot.send_message(hd.ADMIN, f"🕰 <b>Стара накладна — клієнт не платить</b> · {ui.h(view.run_view(run)['title'])}\n"
                                             f"<b>{ui.h(st['name'])}</b>\n{rows}"
                                             + (f"\n«{ui.h(note)}»" if note else "") + f"\n{ui.h(who)}", parse_mode="HTML")
        except Exception as e:
            log.warning("reys: про стару накладну власникові не повідомлено: %s", e)
    return {"n": len(picked)}


async def a_dispute_undo(uid, a):
    """Клієнт усе ж платить: накладна повертається в точку."""
    run_id, run = _run(uid)
    st = _stop(run, a, free=True)
    back = [i for i in st["inv"] if "DISPUTE" in i["tags"]]
    if not back:
        raise Bad("Тут немає накладних з позначкою «не платить»")
    trial = bool(run.get("demo") or run.get("snap") or uid in hd.trial_ids())
    for inv in back:
        inv["tags"] = sorted(set(inv["tags"]) - {"DISPUTE"})
        inv.pop("dispute", None)
    build.classify(st)
    store.log(run_id, uid, "old_unpaid_undo", stop=st["name"], invoices=[i["no"] for i in back])
    returns.dispute(uid, run_id, run, st, back, trial=trial, cancel=True)
    store.save(run_id, run)
    return {"n": len(back)}


async def a_zabir_items(uid, a):
    """Позиції останніх накладних клієнта — водій забирає товар, якого сьогодні не везли (картка №176)."""
    run_id, run = _run(uid)
    st = _stop(run, a, look=True)
    its = await zabir.items_of(st)
    return {"items": [dict(id=x["id"], no=x["no"], date=x["date"], name=x["name"], qty=x["qty"], price=x["price"],
                           mgr=engine.clean(x.get("mgr", ""))) for x in its], "ask": zabir.asks(st)}


async def a_zabir_take(uid, a):
    """Забране зменшує «до сплати», тому записуємо його до відмітки точки: гроші вже мають бути пораховані з ним."""
    run_id, run = _run(uid)
    if not _stop(run, a)["status"] is None:
        raise Bad("Точку вже відмічено. Натисни «Виправити», познач забране — і відміть оплату знову.")
    st = _stop(run, a, free=True)
    try:
        t = await zabir.take(uid, run_id, run, st, a, trial=bool(run.get("demo") or run.get("snap") or uid in hd.trial_ids()))
    except zabir.Bad as e:
        raise Bad(str(e)) from None
    store.save(run_id, run)
    return {"n": len(t["items"]), "sum": engine.credit(st)}


async def a_zabir_undo(uid, a):
    run_id, run = _run(uid)
    if not _stop(run, a)["status"] is None:
        raise Bad("Точку вже відмічено. Спершу «Виправити».")
    st = _stop(run, a, free=True)
    try:
        zabir.undo(uid, run_id, run, st, str(a.get("id") or ""), trial=bool(run.get("demo") or run.get("snap") or uid in hd.trial_ids()))
    except zabir.Bad as e:
        raise Bad(str(e)) from None
    store.save(run_id, run)
    return {}


async def zabir_photo(request: web.Request):
    """Фото забраного товару — лише складу на цьому ж сервері (ключ, без зовнішнього проксі)."""
    if not sklad.key() or any(h in request.headers for h in ("X-Forwarded-For", "X-Forwarded-Host", "X-Real-IP", "Forwarded", "Via")):
        raise web.HTTPNotFound()
    if not sklad.same(request.headers.get("X-Sklad-Key", ""), sklad.key()):
        raise web.HTTPForbidden()
    pid = request.match_info["pid"]
    if not re.fullmatch(r"[0-9A-Za-z_-]{1,80}", pid):
        raise web.HTTPNotFound()
    path = os.path.join(zabir.photo_dir(), pid + ".jpg")
    if not os.path.isfile(path):
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Content-Type": "image/jpeg", "Cache-Control": "no-store"})


async def a_credit(uid, a):
    """Кому зарахувати точку (власник 03.12): той, хто її відмітив, пропонує напарникові «навпіл» або «віддати».
    Діє лише після згоди напарника; без неї точка лишається своєю. Гроші не рухаються — каса в того, хто взяв."""
    run_id, run = _run(uid)
    st = _stop(run, a, look=True)                        # зарахування можна міняти й після здачі каси: гроші воно не чіпає
    s, mode = st.get("status"), a.get("mode")
    mates_ = [t for t in team_of(uid, run) if t != uid]
    if not s or s.get("by") != uid:
        raise Bad("Зарахування міняє той, хто відмітив точку")
    if not mates_:
        raise Bad("Ти їдеш сам — ділити нема з ким")
    if mode not in ("mine", "half", "give"):
        raise Bad("Вибери: моя, навпіл чи напарнику")
    was = s.get("credit")
    if was and was.get("ok"):
        raise Bad("Уже погоджено з напарником. Скасувати може він.")
    if mode == "mine":
        s.pop("credit", None)
    else:
        s["credit"] = {"mode": mode, "to": mates_[0], "ok": False, "ts": store.now()}
    store.log(run_id, uid, "credit", stop=st["name"], mode=mode, to=mates_[0] if mode != "mine" else None)
    store.save(run_id, run)
    return {}


def asks(uid):
    """Запити до цієї людини: напарник пропонує зарахувати точку навпіл або віддає її. Видно і в зданому сьогодні рейсі."""
    names, out = store.known_people(), []
    for run_id, run, _ in store.runs_today(uid):
        for i, st in enumerate(run["stops"]):
            c = (st.get("status") or {}).get("credit")
            if c and c.get("to") == uid and not c.get("ok"):
                out.append({"run": run_id, "i": i, "name": st["name"], "mode": c.get("mode"),
                            "who": names.get(st["status"].get("by")) or "Напарник"})
    return out


async def a_credit_ok(uid, a):
    """Напарник відповідає одним дотиком: згоден — точка зараховується, як просили; ні — лишається в того, хто відмітив.
    Погоджене напарник може й повернути. Працює і в рейсі, де касу сьогодні вже здано: точки в рядках перераховуються."""
    try:
        want, i = int(a.get("run")), int(a.get("i"))
    except (TypeError, ValueError):
        raise Bad("Запиту вже немає") from None
    got = next(((rid, run, live) for rid, run, live in store.runs_today(uid) if rid == want), None)
    st = got[1]["stops"][i] if got and 0 <= i < len(got[1]["stops"]) else None
    c = (st.get("status") or {}).get("credit") if st else None
    if not c or c.get("to") != uid:
        raise Bad("Запиту вже немає")
    run_id, run, live = got
    if a.get("ok") is True:
        c.update(ok=True, ok_ts=store.now())
    else:
        st["status"].pop("credit", None)
    store.log(run_id, uid, "credit_ok", stop=st["name"], mode=c.get("mode"), ok=a.get("ok") is True, by=st["status"].get("by"))
    store.save(run_id, run) if live else store.amend(run_id, run)
    team = store.crew(run.get("sheet_ref", "")) or [uid]
    if daily.enabled():                                  # касу вже хтось здав — рядки є: точки й штуки перераховуємо обом
        daily.repoint(run_id, run, team)
        for t in team:
            if daily.has_row(run_id, t):
                daily.start_enrich(run_id, run, t, team)
    return {"menu": await menu(uid, quick=True)} if not store.open_run(uid)[1] else {}


def day_points(uid):
    """Точки людини за сьогодні з урахуванням погодженого: скільки всього, скільки навпіл, віддав і отримав."""
    out = {"points": 0.0, "half": 0, "gave": 0, "got": 0}
    for _, run, _ in store.runs_today(uid):
        if run.get("demo") or run.get("snap"):
            continue
        team, closer = store.crew(run.get("sheet_ref", "")) or [uid], engine.final_by(run)
        for st in run["stops"]:
            c, by = engine.agreed(st), (st.get("status") or {}).get("by")
            out["points"] += engine.share(st, uid, team, closer)
            if c and (by == uid or c.get("to") == uid):
                out["half" if c["mode"] == "half" else "gave" if by == uid else "got"] += 1
    out["points"] = round(out["points"], 1)
    return out


async def a_fix(uid, a):
    run_id, run = _run(uid)
    st = _stop(run, a)
    store.log(run_id, uid, "fix", stop=st["name"], was=st["status"])
    returns.cancel(uid, run_id, run, st, trial=uid in hd.trial_ids())
    st["status"] = None
    store.save(run_id, run)
    return {}


async def a_items(uid, a):
    run_id, run = _run(uid)
    st = _stop(run, a, look=True)
    if not engine.riding(st):
        raise Bad("У цій точці сьогодні немає накладних")
    fresh = st.get("items") is None
    items = await hd.load_items(st)
    if fresh:
        _put(run_id, run, a, "items")
    return {"items": [{"ii": x[0], "li": x[1], "name": x[2], "qty": x[3], "price": x[4],
                       "no": st["inv"][x[0]]["no"], "mgr": engine.clean(st["inv"][x[0]].get("manager", ""))}
                      for x in items]}


def _one_problem(st, kind, row):
    try:
        it = hd.find_item(st, int(row.get("ii")), int(row.get("li")))
        qty = float(row.get("qty"))
    except (TypeError, ValueError, AttributeError):
        it, qty = None, 0
    if not it or not 0 < qty <= it[3]:
        raise Bad("Позицію не знайдено. Відкрий список заново.")
    return it, qty


async def a_problem(uid, a):
    """Одна позиція або список (rows) — список записується весь або не записується зовсім."""
    run_id, run = _run(uid)
    st = _stop(run, a, free=True)
    kind = a.get("kind")
    rows = a.get("rows") if isinstance(a.get("rows"), list) else [a]
    if kind not in engine.PROBLEMS or not rows or len(rows) > 200:
        raise Bad("Нічого не позначено")
    if not engine.riding(st):
        raise Bad("У цій точці сьогодні немає накладних")
    picked = [_one_problem(st, kind, r) for r in rows]
    if len({(it[0], it[1]) for it, _ in picked}) != len(picked):
        raise Bad("Позиція позначена двічі")
    for it, qty in picked:
        hd.apply_one(uid, run_id, st, kind, it, qty)
    st.pop("psel", None)
    returns.sync(uid, run_id, run, st, trial=uid in hd.trial_ids())      # відмова, пошкоджене, не той товар — складу одразу
    store.save(run_id, run)
    return {"n": len(picked)}


async def a_other(uid, a):
    """Рішення власника 26.11: «Інший товар» без пошуку — сума не змінюється."""
    run_id, run = _run(uid)
    st = _stop(run, a, free=True)
    kind = a.get("kind")
    if kind not in engine.OTHER_KINDS:
        raise Bad("Тут інший товар не записується")
    if not engine.riding(st):
        raise Bad("У цій точці сьогодні немає накладних")
    engine.add_other(st, kind)
    store.log(run_id, uid, "problem", stop=st["name"], inv="—", kind=kind, item=engine.OTHER_ITEM, qty=0, cut=0)
    returns.sync(uid, run_id, run, st, trial=uid in hd.trial_ids())
    store.save(run_id, run)
    return {}


async def a_expense(uid, a):
    run_id, run = _run(uid)
    kind = str(a.get("kind") or "Нова пошта")[:30]
    v = _money(a.get("sum"))
    run["expenses"].append({"kind": kind, "sum": v, "ts": store.now(), "by": uid})      # витрата — того, хто її записав
    store.log(run_id, uid, "expense", sum=v, kind=kind)
    store.save(run_id, run)
    return {}


async def a_expense_del(uid, a):
    run_id, run = _run(uid)
    try:
        k = int(a.get("k"))
        if k < 0 or run["expenses"][k].get("h") or run["expenses"][k].get("by", uid) != uid:
            raise IndexError                              # здану чи чужу витрату не прибрати
        gone = run["expenses"].pop(k)
    except (TypeError, ValueError, IndexError):
        raise Bad("Витрату не знайдено") from None
    store.log(run_id, uid, "expense_del", **gone)
    store.save(run_id, run)
    return {}


async def a_vehicle(uid, a):
    """Яким авто їде рейс (одне чи кілька). Одне на весь екіпаж; можна змінити до здачі каси."""
    run_id, run = _run(uid)
    if not daily.enabled():
        raise Bad("Вибір авто ще не ввімкнено")
    was = list(run.get("vehicles") or [])
    try:
        cars = daily.set_vehicles(run, a.get("codes"))
    except ValueError as e:
        raise Bad(str(e)) from None
    if cars != was:
        store.log(run_id, uid, "vehicle", cars=cars, was=was)     # кожна пересадка лишається в журналі
        run.setdefault("vehicle_log", []).append({"ts": store.now(), "cars": cars})   # з якого моменту яке авто
        store.save(run_id, run)
    return {}


async def a_skip(uid, a):
    """Навчальний рейс: «одразу до каси» — щоб дійти до здачі каси й витрат, не проклацуючи кожну точку."""
    run_id, run = _run(uid)
    if not run.get("demo"):
        raise Bad("Так можна тільки в навчальному рейсі")
    n = 0
    for st in engine.route(run):
        if not st["status"]:
            (engine.pay_all if engine.due(st) > 0 else engine.mark_given)(st, uid)
            n += 1
    store.log(run_id, uid, "skip", stops=n)
    store.save(run_id, run)
    return {}


async def a_day(uid, a):
    """Звіт за день (власник 02.12): окремо від каси й до кінця дня — ящики за день (і Профа, і Белки), пошта, стан авто.
    Кожен пише своє; дописувати й виправляти можна, чинне останнє. Кожне збереження — в журнал."""
    if not daily.enabled():
        raise Bad("Звіт за день ще не ввімкнено")
    cars = daily.cars_today(uid)
    if not cars:
        raise Bad("Звіт за день — після того, як відкриєш рейс і вибереш авто")
    trial = uid in hd.trial_ids()
    run_id, run = store.open_run(uid)
    test = trial or bool(run and (run.get("demo") or run.get("snap")) and not daily.cars_today(uid, real=True))
    try:
        rec, fresh, was = daily.day_save(uid, a.get("daily"), test=test, cars=cars)
    except ValueError as e:
        raise Bad(str(e)) from None
    store.log(run_id or 0, uid, "day", **rec)
    daily.start_push(uid)
    bot = STATE["bot"]
    if bot and fresh:                                    # пошкодження: фото — в чат, власник дізнається одразу
        daily.wait_photo(uid)
        car = daily.car_name(rec["damage_vehicle"])
        try:
            hd.sent(await bot.send_message(uid, f"📷 <b>Надішли сюди фото пошкодження</b>\n{car}: {rec['damage_desc']}",
                                           parse_mode="HTML"))
            if hd.ADMIN and hd.ADMIN != uid and not test:
                me = store.known_people().get(uid) or str(uid)
                await bot.send_message(hd.ADMIN, f"⚠️ <b>Пошкодження авто {car}</b>\n{me}: {rec['damage_desc']}",
                                       parse_mode="HTML")
        except Exception as e:
            log.warning("reys: про пошкодження не повідомлено: %s", e)
    # Із копії старого звіту: у 51 з 59 днів пара вписувала ту саму повну кількість ящиків. Тепер кожен пише своє й навпіл
    # нічого не ділиться — тож якщо двоє з одного рейсу вписали однакове число, власник має це побачити: можливо, двічі.
    if bot and hd.ADMIN and not test and rec["boxes"] and rec["boxes"] != was.get("boxes"):
        names = store.known_people()
        same = [m for m in mates(uid) if (daily.day_get(m) or {}).get("boxes") == rec["boxes"]]
        if same:
            try:
                who = ", ".join(names.get(x) or str(x) for x in [uid] + same)
                await bot.send_message(hd.ADMIN, f"⚠️ <b>Екіпаж вписав однакові ящики: {rec['boxes']}</b>\n{who}\n"
                                                 f"Кожен пише лише свої. Якщо це ті самі ящики — їх пораховано двічі.", parse_mode="HTML")
            except Exception as e:
                log.warning("reys: про однакові ящики екіпажу не повідомлено: %s", e)
    return {"menu": await menu(uid, quick=True)} if not run else {}


def mates(uid):
    """З ким людина сьогодні їде: екіпаж її відкритих справжніх рейсів і рейсів, де касу вже здавали."""
    out = set(daily.mates_today(uid))
    for f in firms() or [onec.firm()]:
        with onec.use(f):
            _, run = store.open_run(uid)
        if run and not (run.get("demo") or run.get("snap")):
            out |= set(store.crew(run.get("sheet_ref", "")))
    return sorted(out - {uid})


async def a_rating(uid, a):
    """Рейтинг водіїв — окремий екран (власник 29.11: «процес — це сьогоднішній маршрут, а рейтинг — окремо»)."""
    return {"rating": rating.view(uid)}


async def a_parcels(uid, a):
    """Що сьогодні має прийти поштою — підказка над полем «Отримав»."""
    run_id, run = store.open_run(uid)                             # після здачі каси рейсу вже немає — день сьогоднішній
    return {"parcels": await daily.expected(run.get("day", "") if run else str(hd.today()))}


NOTES_TABLE = "reys_notes"          # на сервері це спільна таблиця правок власника: назву задає REYS_NOTES_TABLE


def notes_table() -> str:
    name = os.environ.get("REYS_NOTES_TABLE", NOTES_TABLE)
    return name if re.fullmatch(r"[a-z_][a-z0-9_]{2,40}", name) else NOTES_TABLE


async def a_note(uid, a):
    """Правка власника просто з екрана (рішення 28.11: «нажав на кружочок — і ти одразу»): текст і назва екрана
    лягають у таблицю правок, звідки їх забирає той, хто веде бота. Тільки власник; водії кнопки не бачать."""
    if uid != hd.ADMIN:
        raise Bad("Це тільки для власника")
    text = " ".join(str(a.get("text") or "").split())[:2000]
    if len(text) < 2:
        raise Bad("Напиши або надиктуй, що змінити")
    screen = " ".join(str(a.get("screen") or "").split())[:120]
    t = notes_table()
    with store.db() as c:
        c.execute(f"CREATE TABLE IF NOT EXISTS {t}(id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, screen TEXT, "
                  f"text TEXT, file TEXT, done INTEGER DEFAULT 0)")
        c.execute(f"INSERT INTO {t}(ts, kind, screen, text, file, done) VALUES(?,?,?,?,?,0)",
                  (store.now(), "app", screen, text, ""))
    return {"msg": "Записав"}


VOICE_MAX = 2_500_000               # ~2 хв запису
VOICE_EXT = {"audio/webm": "webm", "audio/mp4": "m4a", "audio/ogg": "ogg", "audio/aac": "aac", "audio/mpeg": "mp3"}


def voice_dir() -> str:
    """Тека для записів правок власника — поруч із базою бота."""
    return os.path.join(os.path.dirname(os.path.abspath(store.DB_PATH)), "pravky")


async def recognize(note_id, path):
    """Розпізнає запис у текст командою з REYS_STT_CMD (шлях до файла дописується в кінець) і кладе текст у рядок правки.
    Команди немає або вона впала — запис однаково лежить у теці, його можна прослухати. Помилки — лише в журнал."""
    cmd = os.environ.get("REYS_STT_CMD", "").strip()
    if not cmd:
        return
    try:
        proc = await asyncio.create_subprocess_exec(*shlex.split(cmd), path, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), 240)
        except asyncio.TimeoutError:
            proc.kill()
            log.warning("reys: розпізнавання правки %s не вклалось у час", note_id)
            return
        if proc.returncode:
            log.warning("reys: розпізнавання правки %s: код %s, %s", note_id, proc.returncode, err.decode("utf-8", "replace")[-300:])
            return
        text = " ".join(out.decode("utf-8", "replace").split())[:4000]
        if text:
            with store.db() as c:
                c.execute(f"UPDATE {notes_table()} SET text=? WHERE id=?", (text, note_id))
    except Exception:
        log.exception("reys: розпізнавання правки %s", note_id)


async def voice(request: web.Request):
    """Голосова правка власника: застосунок сам записує звук (на айфоні сторінка не може ввімкнути диктування клавіатури)
    і шле його сюди. Підпис і право перевіряються ДО читання запису; приймаємо лише від власника, лише звук, до ~2 хв."""
    who = check_init(request.headers.get("X-Reys-Init", ""), STATE["secret"])
    if not who:
        hd.act(0, "401")
        return _json({"ok": False, "msg": "Відкрий рейс кнопкою в боті"}, 401)
    uid, name = who
    if uid != hd.ADMIN:
        hd.act(uid, "403")
        return _json({"ok": False, "msg": "Це тільки для власника"}, 403)
    if too_fast(uid):
        hd.act(uid, "429")
        return _json({"ok": False, "msg": "Забагато запитів. Зачекай хвилину."}, 429)
    hd.act(uid, "app:voice")
    ext = VOICE_EXT.get((request.content_type or "").lower())
    if not ext:
        return _json({"ok": False, "msg": "Це не запис голосу"}, 415)
    size = request.content_length
    if size is None or size > VOICE_MAX:
        return _json({"ok": False, "msg": "Запис задовгий. Скажи коротше — до двох хвилин."}, 413)
    data = await request.read()
    if len(data) < 800:
        return _json({"ok": False, "msg": "Нічого не записалось. Спробуй ще раз."}, 400)
    if len(data) > VOICE_MAX:
        return _json({"ok": False, "msg": "Запис задовгий. Скажи коротше — до двох хвилин."}, 413)
    screen = " ".join(str(request.query.get("screen") or "").split())[:120]
    os.makedirs(voice_dir(), exist_ok=True)
    fname = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}.{ext}"
    path = os.path.join(voice_dir(), fname)
    with open(path, "wb") as f:
        f.write(data)
    t = notes_table()
    with store.db() as c:
        c.execute(f"CREATE TABLE IF NOT EXISTS {t}(id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, screen TEXT, "
                  f"text TEXT, file TEXT, done INTEGER DEFAULT 0)")
        note_id = c.execute(f"INSERT INTO {t}(ts, kind, screen, text, file, done) VALUES(?,?,?,?,?,0)",
                            (store.now(), "voice_app", screen, "", fname)).lastrowid
    task = asyncio.get_running_loop().create_task(recognize(note_id, path))     # розпізнавання — слідом, власник не чекає
    daily.TASKS.add(task)
    task.add_done_callback(daily.TASKS.discard)
    return _json({"ok": True, "msg": "Записав правку"})


async def a_close(uid, a, who=""):
    """Здача каси. Власник 02.12: в екіпажі кожен здає свою — гроші з точок, які відмітив сам, і свої витрати.
    Здача одного рейс іншому не закриває; рейс закривається, коли всі точки відмічено й нездного ні в кого не лишилось.
    Точки без відмітки лишаються в рейсі — тому, хто здає останнім."""
    run_id, run = _run(uid)
    team = team_of(uid, run)
    last = engine.is_last(run, uid, team)
    if not last and (len(team) < 2 or not engine.holds(run, uid)):
        if engine.open_stops(run):
            raise Bad("Ще є точки без відмітки")
        mine = any(h.get("by") == uid for h in run.get("handovers") or [])
        raise Bad("Свою касу ти вже здав" if mine else "У тебе немає грошей до здачі — свою касу здає напарник")
    if daily.enabled() and not run.get("vehicles"):
        raise Bad("Спершу вибери авто")
    trial = uid in hd.trial_ids()
    sub, last, n = engine.hand_over(run, uid, team)
    split = n > 1 or not last                            # касу рейсу здають частинами
    t = engine.totals(sub)
    store.log(run_id, uid, "close", **{k: v for k, v in t.items() if k != "why"}, part=n, last=last)
    if last:
        run["closed"] = sub["closed"] = True
        store.close(run_id, run)
    else:
        store.save(run_id, run)
    kasa.write(run_id, sub, team, trial=trial, by=uid, part=n if split else 0, last=last)      # гроші — бухгалтерії (30.11)
    if daily.enabled():
        try:                                             # каса вже здана — збій звіту її не скасовує
            test = bool(run.get("demo") or run.get("snap") or trial)
            daily.write_row(run_id, run, uid, team, last, test)
            for t_id in team if last else []:            # рейс закрито: рядок — кожному, хто їхав, навіть без відміток
                if not daily.has_row(run_id, t_id):
                    daily.write_row(run_id, run, t_id, team, False, test)
                    daily.start_enrich(run_id, run, t_id, team)   # пробіг авто рахується на першому з екіпажу — навіть якщо він не відмічав
            daily.start_enrich(run_id, run, uid, team)   # штуки з 1С і кілометри — слідом, водій не чекає
        except Exception:
            log.exception("reys: рядок звіту за день не записано (рейс %s)", run_id)
    gone = team if last else ([uid] if engine.done_for(run, uid) else [])
    await after_close(uid, sub, who, run if last else None, team, split, gone)
    v = view.run_view(run)
    names = store.known_people()
    wait = [] if last else [names.get(x, str(x)) for x in team if x != uid and engine.holds(run, x)]
    return {"done": {"hand": t["hand"], "cash": t["cash"], "spent": t["spent"], "unpaid": t["unpaid"],
                     "title": v["title"], "crew": v["crew"], "trial": v["trial"], "split": split, "last": last,
                     "left": len(engine.open_stops(run)), "wait": wait,
                     "firms": [await firm_card(uid, f, hd.today()) for f in firms()] if len(firms()) > 1 else None}}


async def mgr_preview(bot, uid, run, who):
    """Звіт кожному менеджеру по його клієнтах. Менеджерам не шлемо, доки власник не скаже «запускай»."""
    try:
        from . import mgr_report
        reps = mgr_report.build_parts(run, view.run_view(run).get("title", ""), who)
        if not reps or not hd.ADMIN:
            return
        hd.sent(await bot.send_message(hd.ADMIN, f"👁 <b>Приклад: так після рейсу отримають менеджери</b> · {len(reps)}",
                                       parse_mode="HTML"))
        for head, parts in reps.values():
            hd.sent(await fold.send(bot, hd.ADMIN, head, parts))
    except Exception as ex:
        log.warning("reys: звіт менеджерам не зібрано: %s", ex)


def team_of(uid, run):
    """Хто їхав цим рейсом: екіпаж путівки, якщо той, хто здає касу, в ньому; інакше він сам."""
    team = [] if run.get("demo") or run.get("snap") else store.crew(run.get("sheet_ref", ""))
    return team if uid in team else [uid]


async def after_close(uid, run, who, full=None, team=None, split=False, gone=None):
    """Після здачі каси. run — те, що здано зараз (у екіпажі — лише своє); full — увесь рейс, якщо ця здача його закрила.
    Чат чиститься: кнопку рейсу прибираємо в тих, для кого рейс скінчився. Підсумок іде касиру, а не водієві."""
    bot = STATE["bot"]
    if not bot:
        return
    team, names = team or team_of(uid, run), store.known_people()
    for t in team if gone is None else gone:
        chat_id, msg_id = store.screen(t)
        if msg_id:
            try:
                await bot.delete_message(chat_id, msg_id)
            except Exception as e:                      # повідомлення могли стерти руками — це не біда
                log.info("reys: кнопку рейсу не прибрано: %s", e)
            store.set_screen(t, None, None)
    crew = " + ".join(names.get(t) or (who if t == uid else str(t)) for t in team)
    name = f"{names.get(uid) or who or uid} · своя каса (екіпаж {crew})" if split else crew
    trial = uid in hd.trial_ids()                        # власник 30.11: «мої клацання нікуди ні на що не впливають»
    if not run.get("demo") or uid == hd.ADMIN:        # рішення власника 27.11: звіт менеджерам — поки приклад лише йому
        await mgr_preview(bot, uid, run, name)
        try:                                          # 27.11: помилки збору — по комірниках (поки приклад власникові)
            from . import wh_report
            wh = await wh_report.collect(run, view.run_view(run).get("title", ""), name, trial=uid in hd.trial_ids(), parts=True)
            if wh and hd.ADMIN:
                hd.sent(await fold.send(bot, hd.ADMIN, *wh))
        except Exception as ex:
            log.warning("reys: звіт складу не зібрано: %s", ex)
    if run.get("demo"):                              # навчальний рейс нікому не звітує
        return
    if full and tail.enabled() and full.get("tailable") and hd.ADMIN and uid not in hd.trial_ids():
        async def left():                            # що з міських накладних дня лишилось на складі — раз, коли рейс закрито
            try:
                got = await tail.left_behind(full, ignore=hd.trial_ids(), parts=True)
                if got:
                    hd.sent(await fold.send(bot, hd.ADMIN, *got))
            except Exception as e:
                log.warning("reys: звірка складу не надіслана: %s", e)
        task = asyncio.get_running_loop().create_task(left())
        daily.TASKS.add(task)
        task.add_done_callback(daily.TASKS.discard)
    # Підсумок справжнього рейсу має хтось отримати. Касира не вписано — отримує власник.
    # Пробний рейс касиру не йде ніколи: підсумок бачить лише власник, із позначкою «Пробно».
    to = ({hd.ADMIN} if hd.ADMIN else set()) if trial else (hd.ids_from_env("REYS_CASHIER") or ({hd.ADMIN} if hd.ADMIN else set()))
    for cid in to - {uid}:
        try:
            head, parts = ui.report_parts(run, name)
            await fold.send(bot, cid, ("🧪 <b>Пробно — нікуди не пішло</b>\n" if trial else "") + head, parts)
        except Exception as e:
            log.warning("reys: підсумок рейсу %s не надіслано: %s", cid, e)


ACTIONS = {"state": a_state, "menu": a_menu, "start": a_start, "leave": a_leave, "assign": a_assign, "open": a_open,
           "all": _quick(engine.pay_all, "all"), "today": _quick(engine.pay_today, "tod"),
           "given": _quick(engine.mark_given, "gv"), "pick": a_pick, "amount": a_amount, "none": a_none,
           "fix": a_fix, "credit": a_credit, "credit_ok": a_credit_ok, "noload": a_noload, "noload_undo": a_noload_undo, "dispute": a_dispute, "dispute_undo": a_dispute_undo,
           "zabir_items": a_zabir_items, "zabir_take": a_zabir_take, "zabir_undo": a_zabir_undo, "items": a_items, "problem": a_problem, "other": a_other, "expense": a_expense,
           "expense_del": a_expense_del, "close": a_close, "vehicle": a_vehicle,
           "day": a_day, "parcels": a_parcels, "rating": a_rating, "note": a_note, "skip": a_skip}


# ---------- веб ----------

def _json(data, status=200):
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"},
                             dumps=lambda o: json.dumps(o, ensure_ascii=False))


async def api(request: web.Request):
    try:
        raw = await request.read()                         # загальна межа сервера тепер більша (голос), тож тут — своя
        big = request.headers.get("X-Act") == "zabir_take"  # лише «забрав із фото» буває великим; дію називає заголовок
        if len(raw) > (ZABIR_MAX if big else API_MAX):
            return _json({"ok": False, "msg": "Запит завеликий"}, 413)
        body = json.loads(raw)
        act, args = body.get("act"), body.get("args") or {}
        if len(raw) > API_MAX and act != "zabir_take":       # заголовок назвав одну дію, а в тілі — інша
            return _json({"ok": False, "msg": "Запит завеликий"}, 413)
        init = body.get("init") or ""
    except (ValueError, AttributeError):
        return _json({"ok": False, "msg": "Запит не розібрано"}, 400)
    who = check_init(init, STATE["secret"])
    if not who:
        hd.act(0, "401")                                   # без підпису — теж видно сторожу бота
        return _json({"ok": False, "msg": "Відкрий рейс кнопкою в боті"}, 401)
    uid, name = who
    if uid not in hd.TESTERS:
        hd.act(uid, "403")
        return _json({"ok": False, "msg": "Рейс для тебе ще не ввімкнено"}, 403)
    if too_fast(uid):
        log.warning("reys: забагато запитів від %s", uid)
        hd.act(uid, "429")
        return _json({"ok": False, "msg": "Забагато запитів. Зачекай хвилину."}, 429)
    hd.act(uid, f"app:{act}")
    store.saw(uid, name)
    if not working(uid):
        a, b = hours(uid)
        return _json({"ok": False, "shut": True, "msg": f"Бот працює з {a}:00 до {b}:00"})
    fn = ACTIONS.get(act)
    if not fn or not isinstance(args, dict):
        return _json({"ok": False, "msg": "Невідома дія"}, 400)
    firm = args.pop("f", "pk")                             # з якою фірмою зараз працює водій; у кожної свій рейс і своя каса
    with onec.use(firm if firm in onec.FIRMS and onec.configured(firm) else "pk"):
        return _json(await answer(act, fn, uid, args, name))


async def answer(act, fn, uid, args, name):
    try:
        out = await (fn(uid, args, name) if act == "close" else fn(uid, args))
    except Bad as e:
        out = {"ok": False, "msg": str(e)}
    except store.Stale:                                    # напарник відмітив раніше — показуємо свіжий рейс
        out = {"ok": False, "msg": "Напарник щойно щось відмітив. Глянь список і повтори."}
    except onec.OneCError as e:
        out = {"ok": False, "msg": f"1С: {e}"}
    except Exception:
        log.exception("reys: дія %s", act)
        out = {"ok": False, "msg": "Щось пішло не так. Спробуй ще раз."}
    out.setdefault("ok", True)
    if "run" not in out:
        run_id, run = store.open_run(uid)
        out["run"] = view.run_view(run, uid, team_of(uid, run)) if run else None
        if run:
            out["run"]["id"] = run_id                     # щоб відповісти напарникові на запит по точці
    if daily.enabled():                                   # звіт за день — окрема кнопка: що вже вписано
        out["day"] = daily.day_view(uid, pair=bool(mates(uid)))
        if out["day"]:
            out["day"].update(day_points(uid))            # точки рахуються самі — у звіті їх лише видно
    out["asks"] = asks(uid)                               # напарник просить погодити точку
    if out.get("run"):                                    # плашка «Пробно»: навчальний, знімок або рейс власника по справжній путівці
        out["run"]["trial"] = bool(out["run"].get("trial") or uid in hd.trial_ids())
    if out.get("done"):
        out["done"]["trial"] = bool(out["done"].get("trial") or uid in hd.trial_ids())
    out["cfg"] = {"call": os.environ.get("REYS_CALL", "link"), "daily": daily.enabled(), "admin": uid == hd.ADMIN, "firms": len(firms()),
                  "vehicles": daily.vehicles_view() if daily.enabled() else []}
    out["firm"] = onec.firm()
    return out


async def page(request: web.Request):
    with open(PAGE, encoding="utf-8") as f:
        return web.Response(text=f.read(), content_type="text/html", headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"})


async def dial(request: web.Request):
    """Запасний шлях дзвінка: сторінка у звичайному браузері, яка одразу відкриває набір номера."""
    n = request.match_info["n"]
    if not re.fullmatch(r"\d{10,12}", n):
        raise web.HTTPNotFound()
    html = (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<title>Дзвінок</title><body style="font:20px system-ui;text-align:center;padding:40px 16px">'
            f'<a href="tel:+{n}" style="display:block;padding:20px;border-radius:14px;background:#1c8a4b;'
            f'color:#fff;font-weight:700;text-decoration:none">📞 +{n}</a>'
            f'<script>location.href="tel:+{n}"</script>')
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})


async def picture(request: web.Request):
    """Картинки авто з теки img. Тільки свої файли за точною назвою; нічого особистого в них немає."""
    name = request.match_info["name"]
    path = os.path.join(daily.IMG_DIR, name)
    if not re.fullmatch(r"[a-z0-9-]{1,40}\.webp", name) or not os.path.isfile(path):
        raise web.HTTPNotFound()
    with open(path, "rb") as f:
        return web.Response(body=f.read(), content_type="image/webp", headers={
            "Cache-Control": "public, max-age=604800", "X-Content-Type-Options": "nosniff"})


API_MAX = 64 * 1024                 # звичайні запити застосунку — малі
ZABIR_MAX = 1_800_000               # «забрав з минулих накладних» несе стиснене фото


def make_app() -> web.Application:
    app = web.Application(client_max_size=VOICE_MAX + 4096)
    app.router.add_post("/voice", voice)
    app.router.add_get("/internal/route_proposal", sklad.http_proposal)
    app.router.add_post("/internal/route_refresh", sklad.http_refresh)
    app.router.add_get("/internal/zabir_photo/{pid}", zabir_photo)
    app.router.add_get("/", page)
    app.router.add_post("/api", api)
    app.router.add_get("/t/{n}", dial)
    app.router.add_get("/img/{name}", picture)
    return app


async def start(bot):
    """Викликається під час запуску бота. Що б тут не зламалось, бот має працювати далі."""
    runner = None
    try:
        if STATE["runner"]:
            return
        if not url():
            log.info("reys: REYS_WEB_URL не задано — застосунок вимкнено, рейс працює кнопками в чаті")
            return
        STATE.update(bot=bot, secret=secret_for(bot.token))
        runner = web.AppRunner(make_app(), access_log=None)
        await runner.setup()
        host, port = os.environ.get("REYS_WEB_HOST", "127.0.0.1"), int(os.environ.get("REYS_WEB_PORT", "8087"))
        await web.TCPSite(runner, host, port).start()
        STATE["runner"] = runner
        if tail.enabled() and not STATE["tail"]:               # дозамовлення в місто, поки рейс відкритий
            STATE["tail"] = asyncio.get_running_loop().create_task(tail.watch(bot))
        log.info("reys: застосунок слухає %s:%s (%s)", host, port, datetime.now().isoformat(timespec="seconds"))
    except Exception:
        log.exception("reys: застосунок не запустився — рейс працює кнопками в чаті")
        if runner:
            try:
                await runner.cleanup()
            except Exception:
                pass


async def stop():
    task, STATE["tail"] = STATE["tail"], None
    if task:
        task.cancel()
    runner, STATE["runner"] = STATE["runner"], None
    if runner:
        try:
            await runner.cleanup()
        except Exception:
            log.exception("reys: зупинка застосунку")


def ready() -> bool:
    return bool(url() and STATE["runner"])
