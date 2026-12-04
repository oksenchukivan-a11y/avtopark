"""Зв'язок зі складом: пропозиція маршруту на день і погоджений список. 1С — та сама маленька підставна база, що й у «хвості»."""
import asyncio
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiohttp import web as aioweb  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from reys import handlers, onec, sklad, tail, view, web  # noqa: E402
from reys import engine  # noqa: E402
from test_tail import World, add_invoice, close_run, refs  # noqa: E402


def engine_given(st):
    engine.mark_given(st, 333)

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
                    # «Салон Один» — перенесена «на середу» накладна: путівки з нею ми не бачили, знайшли по заявці
                    assert [(s["name"], s["why"]) for s in j["stops"]] == [("Салон Три", "route"), ("Салон Один", "moved")]
                    assert j["sheets"][0]["ref"] == "s3"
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


def test_postponed_invoice_is_found_by_the_order_and_not_counted_twice():
    """Живий рейс 30.11: накладна від середи, у заявці «на понеділок». У понеділковій путівці клієнт стояв лише рядком
    боргу, і накладна в маршрут дня не потрапила — про перенесення ми знали тільки з уже бачених путівок.
    Тепер її знаходимо по заявці; борг із путівки на її суму зменшується, щоб не рахувати ті самі гроші двічі."""
    async def go():
        with Sklad() as f:
            add_invoice(f, "i20", "c2", "2026-11-25T11:59:00", 630, "на понеділок")       # середа → понеділок 30.11
            add_invoice(f, "i21", "c6", "2026-11-26T10:00:00", 200, "на понеділок, самовивіз")
            add_invoice(f, "i22", "c4", "2026-11-26T10:00:00", 300, "на понеділок")       # свій магазин — возять окремо
            # дві заявки одного клієнта на однакову суму: «на понеділок» лише в другій. За сумою пару не вгадати —
            add_invoice(f, "i23", "c5", "2026-11-26T09:00:00", 410, "")                   # беремо заявку, яку 1С сама
            add_invoice(f, "i24", "c5", "2026-11-26T09:30:00", 410, "на понеділок")       # записала в накладну («Сделка»)
            for doc in f.data[tail.REAL]:
                if doc["Ref_Key"] in ("i23", "i24"):                                      # навхрест: за сумою й часом вийшло б навпаки
                    doc["Сделка"] = "oi24" if doc["Ref_Key"] == "i23" else "oi23"
            f.data[tail.SHEET].append({"Ref_Key": "s4", "Number": "0008004", "Date": "2026-11-30T09:00:00", "Контрагенты": [
                {"Контрагент_Key": "c3", "Документ_Key": "i8", "Долг": 0.0},
                {"Контрагент_Key": "c2", "Документ_Key": tail.build.ZERO, "Долг": 880.0},  # борг: 630 цієї накладної + 250 старих
                {"Контрагент_Key": "c1", "Документ_Key": tail.build.ZERO, "Долг": 500.0}]})
            day = dt.date(2026, 11, 30)
            got = await sklad.proposal(day)
            rows = {(s["name"], s["why"]): s for s in got["stops"]}
            two = rows[("Салон Два", "moved")]
            assert [(i["ref"], i["why"], i["from"]) for i in two["inv"]] == [("i20", "moved", "2026-11-25")]
            assert rows[("Салон Два", "debt")]["debt"] == 250.0                           # решта боргу лишилась рядком
            assert rows[("Салон Один", "debt")]["debt"] == 500.0                          # чужого боргу не чіпаємо
            assert [i["ref"] for i in rows[("Салон Ромни", "moved")]["inv"]] == ["i23"]   # саме та, чия заявка «на понеділок»
            assert not [k for k in rows if k[0] == "Свій Магазин №2"]                     # свій магазин возять окремо
            six = rows[("Салон Шість", "moved")]["inv"][0]                                # і «самовивіз», і «на понеділок»:
            assert (six["ref"], six["check"], six["check_text"]) == ("i21", "sv_date", "перевір: св + дата")   # не губимо —
            assert "SV" in six["tags"]                                                    # вирішить начальник складу
            assert "check" not in two["inv"][0]
            # рейс: склад погодив — накладна лягає до точки клієнта, борг із путівки зменшується на її суму
            run = await handlers.load_run("s4")
            st = next(s for s in run["stops"] if s["name"] == "Салон Два")
            assert st["where"] == "debt" and st["sheet_debt"] == 880.0
            added = tail.add(run, [it for it in tail.waits_for(day) if it["ref"] == "i20"])
            assert [a["ref"] for a in added] == ["i20"] and st["where"] == "route" and st["sheet_debt"] == 250.0
            assert [(i["ref"], i["tail"], i["tail_from"]) for i in st["inv"]] == [("i20", "moved", "2026-11-25")]
            # накладна, виписана після друку путівки, у борг ще не входила — борг не чіпаємо
            one = next(s for s in run["stops"] if s["name"] == "Салон Один")
            tail.add(run, [{"ref": "i30", "no": "30", "sum": 100.0, "date": "2026-11-30", "key": "c1", "name": "Салон Один",
                            "tail": "new", "tail_from": "2026-11-30"}])
            assert one["sheet_debt"] == 500.0 and len(one["inv"]) == 1
            # борг уже розкладено по накладних — прибираємо саме цей рядок
            st["debts"] = [{"ref": "i21x", "no": "9", "date": "2026-11-20", "sum": 250.0}, {"ref": "i40", "no": "40", "date": "2026-11-21", "sum": 90.0}]
            tail.add(run, [{"ref": "i40", "no": "40", "sum": 90.0, "date": "2026-11-21", "key": "c2", "name": "Салон Два",
                            "tail": "moved", "tail_from": "2026-11-21"}])
            assert [d["ref"] for d in st["debts"]] == ["i21x"]
            # «св + дата»: склад не погодив — у рейсі це самовивіз, як і було; погодив — їде
            six_item = [it for it in tail.waits_for(day) if it["ref"] == "i21"]
            assert six_item and six_item[0]["check"] == "sv_date"
            tail.add(run, six_item)
            s6 = next(s for s in run["stops"] if s["name"] == "Салон Шість")
            assert s6["where"] == "skip" and s6["skip_why"] == ["SV"]
            await sklad.apply(run, {"approved": True, "clients": [{"client_ref": "c6", "inv_refs": ["i8", "i20", "i21", "i30", "i40"]}]}, live=True)
            assert s6["where"] == "route" and "SV" not in s6["inv"][0]["tags"]
            # довезли — наступного разу її вже не пропонуємо
            st["inv"] = [i for i in st["inv"] if i["ref"] == "i20"]
            engine_given(st)
            close_run(333, run)
            again = await sklad.proposal(dt.date(2026, 11, 30))
            assert not [s for s in again["stops"] if s["why"] == "moved" and s["name"] == "Салон Два"]
    asyncio.run(go())


def test_invoice_postponed_to_today_is_ticked_and_never_hides_as_a_debt():
    """Жива вада 04.12: дві накладні від четверга з «на п'ятницю» у п'ятничну путівку не потрапили — склад мав дописати
    їх сам і не дописав; у водія клієнти лишились рядком боргу без товару. Тепер: у пропозиції вони вже з галочкою,
    однакові назви різних клієнтів розрізнено адресою, а в рейсі не погоджена складом накладна стоїть у точці клієнта
    як «склад сьогодні не відвантажує», і з боргу її суму прибрано."""
    async def go():
        with Sklad() as f:
            f.data["Catalog_Контрагенты"].append({"Ref_Key": "c9", "Description": "САЛОН ДВА (вул. Інша 9)", "ДополнительноеОписание": "Сумы"})
            add_invoice(f, "i50", "c2", "2026-11-26T11:00:00", 746.6, "на понеділок")      # четвер → понеділок 30.11
            add_invoice(f, "i51", "c9", "2026-11-30T08:00:00", 120, "")                    # інший клієнт з такою самою назвою
            tail.wait({"ref": "i52", "no": "52", "sum": 90.0, "date": "2026-11-25", "key": "c1", "name": "Салон Один", "addr": "вул. А 1",
                       "manager": "", "comment": "на п'ятницю", "tags": [], "tail": "moved", "tail_from": "2026-11-25"},
                      "2026-11-27", "2026-11-25")                                            # перенесена на п'ятницю 27.11, не довезена
            f.data[tail.SHEET].append({"Ref_Key": "s4", "Number": "0008004", "Date": "2026-11-30T09:00:00", "Контрагенты": [
                {"Контрагент_Key": "c3", "Документ_Key": "i8", "Долг": 0.0},
                {"Контрагент_Key": "c9", "Документ_Key": "i51", "Долг": 0.0},
                {"Контрагент_Key": "c2", "Документ_Key": tail.build.ZERO, "Долг": 746.6}]})   # у путівці — лише борг на суму накладної
            day = dt.date(2026, 11, 30)
            got = await sklad.proposal(day)
            moved = {i["ref"]: (st, i) for st in got["stops"] if st["why"] == "moved" for i in st["inv"]}
            st2, i50 = moved["i50"]
            assert i50["checked"] is True and st2["checked"] is True                       # на сьогодні — галочка вже стоїть
            assert not [st for st in got["stops"] if st["why"] == "debt" and st["key"] == "c2"]   # і боргом вона не дублюється
            assert moved["i52"][1]["checked"] is False                                     # прострочена з іншого дня — склад вирішує сам
            names = {st["key"]: (st["name"], st.get("name_raw")) for st in got["stops"]}
            assert names["c2"] == ("Салон Два · вул. Б 2", "Салон Два") and names["c9"] == ("САЛОН ДВА · вул. Інша 9", "САЛОН ДВА")
            assert names["c3"][1] is None                                                  # кого ні з ким не сплутати — як було
            # склад погодив без неї (як 04.12): у рейсі вона не зникає і не стає боргом
            run = await handlers.load_run("s4")
            st = next(x for x in run["stops"] if x["key"] == "c2")
            assert (st["where"], st["sheet_debt"], st["inv"]) == ("debt", 746.6, [])       # так було: водій бачив лише борг
            await sklad.apply(run, {"approved": True, "approved_by": "склад", "clients": [{"client_ref": "c3", "inv_refs": ["i8", "i51"]}]})
            st = next(x for x in run["stops"] if x["key"] == "c2")
            assert st["where"] == "skip" and st["skip_why"] == ["HOLD"] and st["sheet_debt"] == 0.0
            assert [(i["ref"], i["tail"], "HOLD" in i["tags"]) for i in st["inv"]] == [("i50", "moved", True)]
            v = next(x for x in view.run_view(run)["stops"] if x["name"] == "Салон Два")
            assert v["where"] == "skip" and v["due"] == 0 and [(w["no"], w["why"]) for w in v["wait"]] == [(st["inv"][0]["no"], "склад сьогодні не відвантажує")]
            assert run["approved"]["held"] >= 1
            # склад схаменувся й додав її після виїзду — накладна їде, гроші за неї до збору
            await sklad.apply(run, {"approved": True, "clients": [{"client_ref": "c3", "inv_refs": ["i8", "i51", "i50"]}]}, live=True)
            st = next(x for x in run["stops"] if x["key"] == "c2")
            assert st["where"] == "route" and "HOLD" not in st["inv"][0]["tags"]
            assert next(x for x in view.run_view(run)["stops"] if x["name"] == "Салон Два")["due"] == 746.6
            # обласний рейс міських перенесених не збирає
            for c in f.data["Catalog_Контрагенты"]:
                c["ДополнительноеОписание"] = "Ромни"
            web.SHEETS.clear()
            far = await handlers.load_run("s4")
            await sklad.apply(far, {"approved": True, "clients": [{"client_ref": "c3", "inv_refs": ["i8", "i51"]}]})
            assert not [i for x in far["stops"] for i in x["inv"] if i["ref"] == "i50"]
    asyncio.run(go())


def test_sv_is_a_shelf_and_mixed_comments_go_to_the_warehouse_chief():
    """«св» у менеджерів — полиця самовивозу; «покласти св» — відкласти туди (перевірено по заявках листопада в 1С).
    Сам по собі це самовивіз. Коли поруч день доставки або «везти» — не вгадуємо, а позначаємо складу на перевірку."""
    from reys.tags import check_of, tags_of
    d = dt.date(2026, 11, 27)
    for text, want in (("покласти св , Круз -10%, сага -10%, на понеділок ", "sv_date"),      # живий рейс 30.11
                       ("покласти св, везти на вул. Х 1", "sv_deliver"), ("завезти в салон, св", "sv_deliver"),
                       ("покласти св", ""), ("св", ""), ("св, зараз забере", ""), ("-30%, св, сьогодні забере", ""),
                       ("привезе сама, св", ""), ("самовивіз", ""), ("на понеділок", ""),
                       ("З св на доставку", ""), ("15%,на четвер , з св на доставку", "")):   # передумали — це вже доставка
        assert check_of(text, d) == want, text
    assert tags_of("покласти св") == {"SV"} and "SV" not in tags_of("з св на доставку")
    assert "SV" in tags_of("покласти св , на понеділок")                    # позначка лишається: без складу це самовивіз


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
                # водій сам відмітив «товару нема в машині» — склад це повторним погодженням не скасовує
                run = store.get(rid)
                three = next(s for s in run["stops"] if s["name"] == "Салон Три")
                three["inv"][0]["tags"] = sorted(set(three["inv"][0]["tags"]) - {"HOLD"} | {"NOLOAD"})
                tail.build.classify(three)
                store.save(rid, run)
                answer[0] = appr("i8", "i10")
                assert await sklad.refresh(day, "pk") == []
                assert refs(store.get(rid), "skip") == {"Салон Три": [("i8", "")]}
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
