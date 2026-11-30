"""Зв'язок зі складом: пропозиція маршруту на день і погоджений список. 1С — та сама маленька підставна база, що й у «хвості»."""
import asyncio
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiohttp import web as aioweb  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from reys import handlers, onec, sklad, tail, view, web  # noqa: E402
from test_tail import World, add_invoice, refs  # noqa: E402

KEY = "ключ-складу-для-перевірки"


class Sklad(World):
    """Світ «хвоста», але сам хвіст вимкнено: маршрут тепер погоджує склад."""
    def __enter__(self):
        f = super().__enter__()
        os.environ["REYS_TAIL"] = "0"
        web.SHEETS.clear(); sklad.MADE.clear(); sklad.SEEN.clear()
        return f

    def __exit__(self, *a):
        for k in ("SKLAD_INTERNAL_KEY", "SKLAD_ROUTE_URL", "REYS_1C_URL_BK"):
            os.environ.pop(k, None)
        super().__exit__(*a)


def test_proposal_says_why_each_invoice_is_in_the_day():
    async def go():
        with Sklad() as f:
            mon = await sklad.proposal(dt.date(2026, 11, 23))                       # понеділок: у путівці й відкладена «на середу»
            assert [(s["name"], s["why"], [i["ref"] for i in s["inv"]]) for s in mon["stops"]] == \
                [("Салон Один", "route", ["i1"]), ("Салон Два", "route", ["i2"]), ("Салон Три", "after_print", ["i3"])]
            assert "DATE" in mon["stops"][0]["inv"][0]["tags"] and mon["stops"][0]["inv"][0]["deliver"] == "2026-11-25"
            assert mon["sheets"][0]["ref"] == "s1" and mon["sheets"][0]["printed"] == "2026-11-23T13:00"
            add_invoice(f, "i10", "c1", "2026-11-24T16:00:00", 100)                 # виписана у вівторок після друку
            wed = await sklad.proposal(dt.date(2026, 11, 25))
            got = {s["name"]: (s["why"], [(i["ref"], i.get("why", "")) for i in s["inv"]]) for s in wed["stops"]}
            assert got == {"Салон Три": ("route", [("i8", "")]),
                           "Салон Один": ("moved", [("i1", "moved"), ("i10", "after_print")])}   # перенесена на середу + після друку
            assert all(set(s) >= {"key", "client_ref", "name", "addr", "manager", "inv", "debts", "why"} for s in wed["stops"])
            assert {s["client_ref"] for s in wed["stops"]} == {"c1", "c3"}                  # ключ клієнта з бази фірми — як просив склад
            assert set(wed["stops"][0]["inv"][0]) >= {"ref", "no", "sum", "date", "tags", "comment", "deliver"}
    asyncio.run(go())


def test_proposal_endpoint_is_for_the_warehouse_only():
    async def go():
        with Sklad() as f:
            client = TestClient(TestServer(web.make_app()))
            await client.start_server()
            try:
                ask = lambda q="date=2026-11-25&firm=pk", **h: client.get("/internal/route_proposal?" + q, headers=h)   # noqa: E731
                assert (await ask(**{"X-Sklad-Key": KEY})).status == 503                 # ключ не задано — зв'язку немає
                os.environ["SKLAD_INTERNAL_KEY"] = KEY
                assert (await ask()).status == 403 and (await ask(**{"X-Sklad-Key": "не той"})).status == 403
                assert (await ask(**{"X-Sklad-Key": KEY, "X-Forwarded-For": "203.0.113.5"})).status == 404   # ззовні — ніби немає
                for bad in ("date=2026-11-25&firm=ik", "date=вчора&firm=pk", "firm=pk", "date=2020-01-01&firm=pk"):
                    assert (await ask(bad, **{"X-Sklad-Key": KEY})).status == 400, bad
                assert (await ask("date=2026-11-25&firm=bk", **{"X-Sklad-Key": KEY})).status == 503   # базу Белки не підключено
                keep = sklad.date
                sklad.date = type("D", (dt.date,), {"today": classmethod(lambda c: dt.date(2026, 11, 25))})
                try:
                    r = await ask(**{"X-Sklad-Key": KEY})
                    j = await r.json()
                    assert r.status == 200 and j["ok"] and (j["date"], j["firm"]) == ("2026-11-25", "pk")
                    assert [s["name"] for s in j["stops"]] == ["Салон Три"] and j["sheets"][0]["ref"] == "s3"
                    n = len(f.calls)
                    assert (await ask(**{"X-Sklad-Key": KEY})).status == 200 and len(f.calls) == n   # удруге — без 1С
                    os.environ["REYS_1C_URL_BK"] = "http://stub-bk"                     # Белка: та сама дорога, своя база
                    seen = []
                    real = f.call
                    async def spy(tool, **a):
                        seen.append(onec.firm())
                        return await real(tool, **a)
                    onec.call = spy
                    r = await ask("date=2026-11-25&firm=bk", **{"X-Sklad-Key": KEY})
                    assert r.status == 200 and (await r.json())["firm"] == "bk" and set(seen) == {"bk"} and onec.firm() == "pk"
                    # оновлення відкритих рейсів — тією самою дорогою: лише склад, лише зсередини
                    push = lambda **h: client.post("/internal/route_refresh?date=2026-11-25&firm=pk", headers=h)   # noqa: E731
                    assert (await push()).status == 403 and (await push(**{"X-Sklad-Key": KEY, "Via": "1.1 proxy"})).status == 404
                    assert (await client.get("/internal/route_refresh?date=2026-11-25&firm=pk", headers={"X-Sklad-Key": KEY})).status == 405
                    r = await push(**{"X-Sklad-Key": KEY})
                    assert r.status == 200 and (await r.json()) == {"ok": True, "date": "2026-11-25", "firm": "pk", "runs": []}
                finally:
                    sklad.date = keep
            finally:
                await client.close()
    asyncio.run(go())


def test_driver_rides_what_the_warehouse_approved():
    async def go():
        with Sklad() as f:
            await sklad.proposal(dt.date(2026, 11, 23))                               # запам'ятали відкладену i1 на середу
            add_invoice(f, "i10", "c1", "2026-11-24T16:00:00", 100, "набрати")
            asked, answer = [], [None]
            async def route(request):
                asked.append((request.headers.get("X-Sklad-Key"), dict(request.query)))
                return aioweb.json_response(answer[0]) if answer[0] is not None else aioweb.Response(status=500)
            app = aioweb.Application(); app.router.add_get("/internal/route", route)
            srv = TestServer(app); await srv.start_server()
            try:
                os.environ["SKLAD_ROUTE_URL"] = str(srv.make_url("/internal/route"))
                plain = await handlers.load_run("s3")                                 # ключа немає — склад не питаємо
                assert refs(plain) == {"Салон Три": [("i8", "")]} and "approved" not in plain and asked == []
                os.environ["SKLAD_INTERNAL_KEY"] = KEY
                for ans in (None, {"approved": False, "clients": []}, {"approved": True, "clients": []},
                            {"approved": True, "clients": [{"client_ref": "zz", "inv_refs": ["невідома"]}]}):
                    answer[0] = ans; sklad.SEEN.clear()
                    run = await handlers.load_run("s3")                               # мовчить / не погоджено / порожньо / чуже
                    assert refs(run) == {"Салон Три": [("i8", "")]} and "approved" not in run, ans
                assert asked[0] == (KEY, {"date": "2026-11-25", "firm": "pk"})
                answer[0] = {"approved": True, "approved_by": "Начальник складу", "approved_at": "2026-11-25T08:40:00",
                             "clients": [{"client_ref": "c1", "name": "Салон Один", "inv_refs": ["i1", "i10"]}]}
                sklad.SEEN.clear()
                run = await handlers.load_run("s3")
                assert refs(run) == {"Салон Один": [("i1", "moved"), ("i10", "new")]}  # перенесена + виписана після друку
                assert refs(run, "skip") == {"Салон Три": [("i8", "")]}               # з путівки, але склад не відвантажує
                assert run["approved"] == {"by": "Начальник складу", "at": "2026-11-25T08:40:00", "held": 1, "added": 2}
                v = {s["name"]: s for s in view.run_view(run)["stops"]}
                assert v["Салон Три"]["wait"][0]["why"] == "склад сьогодні не відвантажує"
                one = next(s for s in run["stops"] if s["name"] == "Салон Один")
                assert one["addr"] == "вул. А 1" and "CALL" in one["inv"][1]["tags"] and one["inv"][1]["manager"]
                n = len(asked)
                await handlers.load_run("s3")
                assert len(asked) == n                                                # хвилину склад удруге не турбуємо
            finally:
                await srv.close()
    asyncio.run(go())


def test_open_run_follows_the_warehouse_after_departure():
    """Живий запуск 30.11: склад дописав накладні, коли рейс уже їхав, і їх довелось вносити в рейс руками.
    Тепер відкритий рейс доводиться до погодженого сам: дописане їде, зняте — «склад не відвантажує», відмічене не чіпаємо."""
    from reys import engine, store
    async def go():
        with Sklad() as f:
            answer = [None]
            async def route(request):
                return aioweb.json_response(answer[0])
            app = aioweb.Application(); app.router.add_get("/internal/route", route)
            srv = TestServer(app); await srv.start_server()
            try:
                os.environ["SKLAD_ROUTE_URL"] = str(srv.make_url("/internal/route"))
                os.environ["SKLAD_INTERNAL_KEY"] = KEY
                day = dt.date(2026, 11, 25)
                appr = lambda *refs: {"approved": True, "approved_by": "Начальник складу", "approved_at": "2026-11-25T08:40:00",  # noqa: E731
                                      "clients": [{"client_ref": "x", "inv_refs": list(refs)}]}
                answer[0] = appr("i8")
                run = await handlers.load_run("s3")
                assert refs(run) == {"Салон Три": [("i8", "")]} and "_resync" not in run
                rid = store.create(333, run)
                assert await sklad.refresh(day, "pk") == []                             # нічого не змінилось — рейс не чіпаємо
                add_invoice(f, "i10", "c1", "2026-11-24T16:00:00", 100, "набрати")
                answer[0] = appr("i8", "i10")                                           # склад дописав накладну після виїзду
                got = await sklad.refresh(day, "pk")
                assert [(g["run"], g["added"], g["held"], g["freed"]) for g in got] == [(rid, 1, 0, 0)]
                run = store.get(rid)
                assert refs(run) == {"Салон Три": [("i8", "")], "Салон Один": [("i10", "new")]} and "_resync" not in run
                assert await sklad.refresh(day, "pk") == []                             # повторний виклик нічого не дублює
                answer[0] = appr("i10")                                                 # зняв i8
                assert [(g["held"], g["freed"]) for g in await sklad.refresh(day, "pk")] == [(1, 0)]
                assert refs(store.get(rid), "skip") == {"Салон Три": [("i8", "")]}
                answer[0] = appr("i8", "i10")                                           # і повернув
                assert [(g["held"], g["freed"]) for g in await sklad.refresh(day, "pk")] == [(0, 1)]
                run = store.get(rid)
                assert refs(run) == {"Салон Три": [("i8", "")], "Салон Один": [("i10", "new")]}
                engine.mark_given(next(s for s in run["stops"] if s["name"] == "Салон Один"), 333)
                store.save(rid, run)
                answer[0] = appr("i8")                                                  # зняв те, що водій уже віддав — пізно
                assert await sklad.refresh(day, "pk") == []
                one = next(s for s in store.get(rid)["stops"] if s["name"] == "Салон Один")
                assert one["status"] and "HOLD" not in one["inv"][0]["tags"]
                assert await sklad.refresh(day, "bk") == [] and await sklad.refresh(dt.date(2026, 11, 26), "pk") == []
            finally:
                await srv.close()
    asyncio.run(go())


def test_each_firm_has_its_own_base_and_postponed_list():
    with Sklad():
        os.environ["REYS_1C_URL_BK"] = "http://stub-bk"
        assert onec.firm() == "pk" and onec.url() == "http://stub" and onec.configured("bk") and not onec.configured("ik")
        item = {"ref": "x1", "no": "1", "sum": 1.0, "key": "c", "name": "К", "tail": "moved"}
        with onec.use("bk"):
            assert onec.firm() == "bk" and onec.url() == "http://stub-bk"
            tail.wait(item, "2026-11-25", "2026-11-23")
            assert [w["ref"] for w in tail.waits_for("2026-11-25", strict=True)] == ["x1"]
        assert onec.firm() == "pk" and tail.waits_for("2026-11-25", strict=True) == []   # відкладене Белки Профу не видно
        with onec.use("невідома"):
            assert onec.firm() == "pk"
