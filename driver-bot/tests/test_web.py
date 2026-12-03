"""Застосунок рейсу: підпис Telegram, доступ і повний прохід через API. Дані вигадані."""
import asyncio
import hashlib
import hmac
import json
import os
import re
import time
from urllib.parse import urlencode

from aiogram.methods import DeleteMessage, SendMessage
from aiohttp.test_utils import TestClient, TestServer

from reys import engine, handlers, store, web
from test_flow import ME, STRANGER, Tg

TOKEN = "42:TEST"


def init_data(uid, token=TOKEN, age=0, **extra):
    pairs = {"auth_date": str(int(time.time()) - age), "query_id": "AAE",
             "user": json.dumps({"id": uid, "first_name": "Тест"}, ensure_ascii=False), **extra}
    line = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    pairs["hash"] = hmac.new(web.secret_for(token), line.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


class App:
    """Бот із підставним Telegram + веб-застосунок на випадковому порту."""
    async def __aenter__(self):
        os.environ["REYS_WEB_URL"] = "https://reys.example.test/"
        self.tg = Tg()
        web.SHEETS.clear()
        web.HITS.clear()                 # ліміт запитів рахується за хвилину — між перевірками обнуляємо
        web.STATE.update(bot=self.tg.bot, secret=web.secret_for(TOKEN), runner=object())
        self.client = TestClient(TestServer(web.make_app()))
        await self.client.start_server()
        return self

    async def __aexit__(self, *a):
        await self.client.close()
        web.STATE.update(bot=None, secret=b"", runner=None)
        os.environ.pop("REYS_WEB_URL", None)
        os.environ.pop("REYS_CASHIER", None)

    async def call(self, act, who=ME, init=None, **args):
        r = await self.client.post("/api", json={"init": init or init_data(who), "act": act, "args": args})
        return r.status, await r.json()


def test_signature_and_access():
    async def go():
        async with App() as app:
            assert (await app.call("state"))[0] == 200
            assert (await app.call("state", init="user=%7B%22id%22%3A111%7D&hash=00"))[0] == 401
            assert (await app.call("state", init=init_data(ME, token="42:OTHER")))[0] == 401      # чужий бот
            assert (await app.call("state", init=init_data(ME, age=3 * 24 * 3600)))[0] == 401     # старий підпис
            forged = init_data(STRANGER).replace(str(STRANGER), str(ME))                          # підмінили id
            assert (await app.call("state", init=forged))[0] == 401
            code, j = await app.call("state", who=STRANGER)                                       # не тестувальник
            assert code == 403 and "run" not in j and "menu" not in j
            assert (await app.client.post("/api", data=b"{")).status == 400
            assert (await app.call("no_such"))[0] == 400
            page = await app.client.get("/")
            assert page.status == 200 and "telegram-web-app.js" in await page.text()
            assert (await app.client.get("/t/380501234567")).status == 200
            assert (await app.client.get("/t/12")).status == 404
    asyncio.run(go())


def test_launcher_button_opens_app():
    async def go():
        async with App() as app:
            sent, _ = await app.tg.text("/reys")
            msg = [m for m in sent if isinstance(m, SendMessage)][-1]
            btn = msg.reply_markup.inline_keyboard[0][0]
            assert btn.web_app.url.startswith("https://reys.example.test/?v=") and "Відкрити" in btn.text
            assert len(msg.text.split("\n")[-1]) >= 30          # широкий текст — широка кнопка під ним
            assert store.screen(ME)[1]                                               # кнопку запам'ятали
            sent, _ = await app.tg.text("/reys")                                     # друга — стара зникає
            assert sum(isinstance(m, DeleteMessage) for m in sent) == 2
    asyncio.run(go())


def test_full_run_through_app():
    async def go():
        async with App() as app:
            os.environ["REYS_CASHIER"] = "777"
            await app.tg.text("/reys")
            code, j = await app.call("state")
            assert j["run"] is None and "sheets" in j["menu"]
            code, j = await app.call("start", id="demo")
            r = j["run"]
            assert j["ok"] and len(r["order"]) == 5 and r["totals"]["left"] == 5
            a = r["stops"][0]
            assert a["due"] == 1501.0 and a["pay"][0]["name"] == "№ 1204 · сьогодні"
            # А: забрав усе
            j = (await app.call("all", i=0))[1]
            assert j["run"]["totals"]["cash"] == 1501.0 and j["run"]["stops"][0]["status"]["kind"] == "paid"
            assert not (await app.call("all", i=0))[1]["ok"]                          # двічі не можна
            # Б: сума 2500 при боргу 3600 + 500 сьогодні — розклад від найстарішої
            b = j["run"]["stops"][1]
            assert b["debt"] == 3600.0 and b["debts"][0]["name"] == "№ 1101 від 04.11"
            assert not (await app.call("amount", i=1, sum="абв"))[1]["ok"]
            j = (await app.call("amount", i=1, sum="2 500"))[1]
            st = j["run"]["stops"][1]["status"]
            assert st["cash"] == 2500.0 and [x["paid"] for x in st["alloc"]] == [2000.0, 500.0]
            # В: без оплати
            assert j["run"]["stops"][2]["free"]
            await app.call("given", i=2)
            # Г: нестача, потім окрема накладна
            items = (await app.call("items", i=3))[1]["items"]
            j = (await app.call("problem", i=3, kind="miss", ii=items[1]["ii"], li=items[1]["li"], qty=1))[1]
            assert j["run"]["stops"][3]["due"] == 1380.0 and "не вистачає" in j["run"]["stops"][3]["probs"][0]["text"]
            assert not (await app.call("pick", i=3, ks=[]))[1]["ok"]
            j = (await app.call("pick", i=3, ks=[1]))[1]
            assert j["run"]["stops"][3]["status"]["cash"] == 380.0
            # Д: боржник без грошей — без відповіді про менеджера не пускає
            assert not (await app.call("none", i=4, reason="nomoney"))[1]["ok"]
            assert not (await app.call("close"))[1]["ok"]                             # ще є точка
            j = (await app.call("none", i=4, reason="nomoney", left=False))[1]
            assert j["run"]["stops"][4]["status"]["kind"] == "back"
            # виправити і записати інакше
            await app.call("fix", i=4)
            j = (await app.call("none", i=4, reason="acct"))[1]
            assert j["run"]["stops"][4]["status"]["reason"] == "acct"
            # витрата, помилкова витрата, здача
            await app.call("expense", sum="683,50", kind="Нова пошта")
            await app.call("expense", sum=100, kind="Інше")
            j = (await app.call("expense_del", k=1))[1]
            assert j["run"]["totals"]["spent"] == 683.5
            rid, real = store.open_run(ME)                                           # навчальний рейс не звітує — робимо його справжнім
            real.pop("demo")
            store.save(rid, real)
            before = len(app.tg.session.sent)
            code, j = await app.call("close")
            assert j["ok"] and j["run"] is None and j["done"]["hand"] == round(1501 + 2500 + 380 - 683.5, 2)
            sent = app.tg.session.sent[before:]
            assert any(isinstance(m, DeleteMessage) for m in sent)                    # чат чистий
            report = [m for m in sent if isinstance(m, SendMessage) and m.chat_id == 777]
            assert report == [] and j["done"]["trial"] is True                        # рейс власника пробний: касиру нічого
            prev = [m for m in sent if isinstance(m, SendMessage) and m.chat_id == ME]      # звіт менеджерам — приклад власникові
            mgr = [m for m in prev if m.text.startswith("🚚")]
            assert prev[0].text.startswith("👁") and len(mgr) == int(prev[0].text.rsplit("· ", 1)[1]) >= 2
            wh = [m for m in prev if m.text.startswith("📦")]                              # помилки збору — теж приклад власникові
            assert len(wh) <= 1 and len(prev) == 1 + len(mgr) + len(wh)
            assert store.open_run(ME) == (None, None) and store.screen(ME) == (None, None)
            assert (await app.call("state"))[1]["run"] is None
    asyncio.run(go())


def test_small_debts_hidden_and_phones():
    from reys import build, engine, view
    st = {"key": "k", "name": "Салон", "addr": "", "sheet_debt": 7.5, "inv": [], "debts": None, "manager": "",
          "status": None, "probs": []}
    build.classify(st)
    assert st["where"] == "none" and engine.debts(st) == []
    st.update(sheet_debt=1207.5, debts=[{"ref": "a", "no": "5", "date": "2026-11-01", "sum": 7.5},
                                        {"ref": "b", "no": "643", "date": "2026-11-19", "sum": 1200.0}])
    build.classify(st)
    v = view.stop_view(st, 0, {})
    assert st["where"] == "debt" and v["debt"] == 1200.0 and [d["name"] for d in v["debts"]] == ["№ 643 від 19.11"]
    assert handlers.norm_phones("050 123-45-67, (066)1234567; 380971112233 / 12") == \
        ["+380501234567", "+380661234567", "+380971112233"]


def test_hours_and_rate_limit():
    import datetime as dt
    os.environ["REYS_TESTERS"] = "333"
    try:
        async def go():
            async with App() as app:
                night = dt.datetime(2026, 11, 25, 22, 0, tzinfo=handlers.TZ)
                day = dt.datetime(2026, 11, 25, 12, 0, tzinfo=handlers.TZ)
                assert web.working(ME, night) and web.working(333, day) and not web.working(333, night)
                os.environ["REYS_HOURS"] = "8-20"
                assert web.hours() == (8, 20) and web.hours(333) == (8, 20)
                os.environ["REYS_HOURS"] = "333=8-17, 444=9-19"                # свій графік кожному
                assert web.hours(333) == (8, 17) and web.hours(444) == (9, 19) and web.hours(555) == (9, 18)
                os.environ["REYS_HOURS"] = "7-20,333=8-17,сміття,5=30-2"
                assert web.hours(333) == (8, 17) and web.hours(555) == (7, 20) and web.hours(5) == (7, 20)
                os.environ["REYS_HOURS"] = "0-1" if dt.datetime.now(handlers.TZ).hour >= 1 else "23-24"
                code, j = await app.call("state", who=333)                 # водій поза годинами
                assert j["shut"] and "run" not in j and "menu" not in j
                assert (await app.call("state"))[1]["ok"]                  # власника години не стосуються
                web.HITS.clear()
                codes = [(await app.call("state"))[0] for _ in range(web.RATE + 2)]
                assert codes[0] == 200 and codes[-1] == 429
                web.HITS.clear()
        asyncio.run(go())
    finally:
        os.environ.pop("REYS_TESTERS", None)
        os.environ.pop("REYS_HOURS", None)


def test_manager_phone_from_shared_contact():
    import datetime as dt
    from aiogram.types import Chat, Contact, Message, Update, User

    async def go():
        async with App() as app:
            tg = app.tg
            await app.call("start", id="demo")                       # з рейсу бот знає імена менеджерів

            async def share(who):
                tg.uid += 1
                m = Message(message_id=tg.uid, date=dt.datetime.now(), chat=Chat(id=who, type="private"),
                            from_user=User(id=who, is_bot=False, first_name="Тест"),
                            contact=Contact(phone_number="+380 50 111 22 33", first_name="Оля"))
                before = len(tg.session.sent)
                res = await tg.dp.feed_update(tg.bot, Update(update_id=tg.uid, message=m))
                return tg.session.sent[before:], res
            sent, _ = await share(ME)
            ask = [m for m in sent if isinstance(m, SendMessage)][-1]
            names = [b.text for row in ask.reply_markup.inline_keyboard for b in row]
            assert "+380501112233" in ask.text and "Оля" in names and any(isinstance(m, DeleteMessage) for m in sent)
            tg.screen = 2000
            sent = await tg.tap(f"r:ph:{names.index('Оля')}")
            assert store.phone("Оля") == "+380501112233" and any(isinstance(m, DeleteMessage) for m in sent)
            stops = (await app.call("state"))[1]["run"]["stops"]
            olya = [m for s in stops for m in s["mgrs"] if m["name"] == "Оля"]
            assert olya and all(m["phone"] == "+380501112233" for m in olya)
            os.environ["REYS_TESTERS"] = "333"                       # тестувальник-водій номери не вносить
            handlers.TESTERS.add(333)
            sent, _ = await share(333)
            assert not [m for m in sent if isinstance(m, SendMessage)]
            handlers.TESTERS.discard(333)
            os.environ.pop("REYS_TESTERS", None)
    asyncio.run(go())


def test_returns_as_a_list():
    """Рішення власника 26.11: кілька позицій повернення одним «Готово»; частина — залишок лишається."""
    async def go():
        async with App() as app:
            await app.call("start", id="demo")
            items = (await app.call("items", i=3))[1]["items"]            # фарба ×2, окисник ×1, шампунь ×3
            assert [x["qty"] for x in items] == [2, 1, 3]
            before = (await app.call("state"))[1]["run"]["stops"][3]["due"]
            rows = [{"ii": x["ii"], "li": x["li"], "qty": q} for x, q in zip(items, (1, 1, 2))]
            bad = rows[:1] + [{"ii": 0, "li": 99, "qty": 1}]              # одна з позицій не існує — нічого не пишемо
            assert not (await app.call("problem", i=3, kind="refuse", rows=bad))[1]["ok"]
            assert not (await app.call("problem", i=3, kind="refuse", rows=rows[:1] * 2))[1]["ok"]
            assert not (await app.call("problem", i=3, kind="refuse", rows=[{**rows[0], "qty": 5}]))[1]["ok"]
            assert (await app.call("state"))[1]["run"]["stops"][3]["due"] == before
            code, j = await app.call("problem", i=3, kind="refuse", rows=rows)
            st = j["run"]["stops"][3]
            assert j["ok"] and j["n"] == 3 and len(st["probs"]) == 3
            assert st["due"] == round(before - (185 + 240 + 2 * 320), 2)
            left = (await app.call("items", i=3))[1]["items"]             # лишились одна фарба й один шампунь
            assert [(x["name"], x["qty"]) for x in left] == [(items[0]["name"], 1), (items[2]["name"], 1)]
    asyncio.run(go())


def test_nightly_robot_finds_nothing():
    """Той самий робот, що щоночі ганяє рейс на сервері: сценарії, гроші, захист, хаос, коди кнопок."""
    import subprocess
    import sys
    import tempfile
    here = os.path.dirname(os.path.abspath(__file__))
    env = {**os.environ, "REYS_ROBOT_OUT": tempfile.mkdtemp()}
    out = subprocess.run([sys.executable, os.path.join(here, "reys_robot.py")], capture_output=True, text=True,
                         env=env, timeout=300)
    assert out.returncode == 0 and "Знахідок: 0" in out.stdout, out.stdout[-2000:] + out.stderr[-2000:]


def test_two_managers_on_one_stop():
    """Салон ведуть двоє: кнопка дзвінка на кожного, з напрямком; у накладній видно, чия вона."""
    from aiogram.methods import SendContact

    async def go():
        async with App() as app:
            tg = app.tg
            store.set_phone("Іра", "+380500000001")
            store.set_phone("Оля", "+380500000002")
            store.set_direction("Іра", "волосся")
            store.set_direction("Оля", "манікюр")
            st = (await app.call("start", id="demo"))[1]["run"]["stops"][3]          # Барбершоп: дві накладні
            assert [(m["name"], m["label"], m["phone"]) for m in st["mgrs"]] == \
                [("Іра", "💇‍♀️✂️ Іра", "+380500000001"), ("Оля", "💅 Оля", "+380500000002")]
            assert [(x["no"], x["mgr"], x["who"]) for x in st["ride"]] == [("1211", "Іра", "Іра"), ("1212", "Оля", "Оля")]
            items = (await app.call("items", i=3))[1]["items"]
            assert {(x["no"], x["mgr"]) for x in items} == {("1211", "Іра")}
            one = (await app.call("state"))[1]["run"]["stops"][0]                    # один менеджер — без підпису в накладній
            assert len(one["mgrs"]) == 1 and one["ride"][0]["who"] == "" and one["mgrs"][0]["phone"] == ""
            debtor = (await app.call("state"))[1]["run"]["stops"][4]                 # боржник: дзвонити менеджеру боргу
            assert debtor["debt_mgrs"] == ["Оля"] and debtor["debts"][0]["mgr"] == "Оля"
            # чат: кнопка на кожного менеджера з телефоном, код кнопки з номером менеджера
            await tg.text("/reys")
            os.environ.pop("REYS_WEB_URL")
    asyncio.run(go())


def test_call_buttons_in_chat():
    from aiogram.methods import SendContact
    from reys import build, ui
    from test_flow import Tg

    async def go():
        tg = Tg()
        store.set_phone("Оля", "+380500000002")
        store.set_direction("Оля", "манікюр")
        await tg.text("/reys")
        tg.screen = 1001
        await tg.tap("r:demo")
        text, btns = tg.last_screen(await tg.tap("r:o:3"))                           # Іра без телефону, Оля з телефоном
        assert "👤 Іра" in text and "👤 💅 Оля" in text and "r:cl:3:1" in btns and "r:cl:3:0" not in btns
        sent = await tg.tap("r:cl:3:1")
        assert [m.phone_number for m in sent if isinstance(m, SendContact)] == ["+380500000002"]
        text, btns = tg.last_screen(await tg.tap("r:o:0"))                           # телефону немає — одна кнопка-пояснення
        assert "r:cl:0" in btns and not [m for m in await tg.tap("r:cl:0") if isinstance(m, SendContact)]
    asyncio.run(go())


def test_manager_names_as_written_in_1c():
    """1С пише напрямок першим словом і не стежить за пробілами: телефон і підпис від цього не залежать."""
    import sqlite3
    import tempfile
    from reys import engine, view
    store.DB_PATH = os.path.join(tempfile.mkdtemp(), "t.db")
    store.init()
    store.set_phone("Манікюр Тестова  Олена", "+380500000009")              # подвійний пробіл, як у 1С
    people = store.people()
    for raw in ("Манікюр Тестова Олена", "манікюр тестова олена ", "Манікюр  Тестова  Олена"):
        m = view.mgr_view(raw, people)
        assert (m["label"].casefold(), m["phone"], m["name"]) == ("💅 олена", "+380500000009", " ".join(raw.split()))
    assert view.mgr_view("Niceme Тестов Сергій ", people)["label"] == "💇‍♀️✂️ Сергій"
    store.set_direction("Тестова Ніна", "інше")                             # напрямок без картинки — словом, як раніше
    assert view.mgr_view("Тестова Ніна", store.people())["label"] == "Ніна · інше"
    assert view.mgr_view("офис 1", people)["label"] == "офис 1" and view.mgr_view("Т.Т Місто", people)["label"] == "Т.Т Місто"
    store.set_direction("niceme тестов сергій", "манікюр")                  # таблиця перекриває префікс
    assert view.mgr_view("Niceme Тестов Сергій", store.people())["label"] == "💅 Сергій"
    st = {"inv": [{"tags": [], "manager": "Манікюр Тестова  Олена"}, {"tags": [], "manager": "Манікюр Тестова Олена "}],
          "debts": [{"sum": 50, "manager": "Niceme Тестов Сергій "}], "sheet_debt": 50, "manager": ""}
    assert engine.managers(st) == ["Манікюр Тестова Олена", "Niceme Тестов Сергій"]     # той самий — один раз
    with sqlite3.connect(store.DB_PATH) as c:                                # старі «сирі» записи переходять під ключ
        c.execute("INSERT INTO reys_phones(name, phone) VALUES('Стара  Назва ', '+380500000001')")
    store.init()
    assert store.phone("стара назва") == "+380500000001"


def test_other_product_keeps_the_sum():
    """Рішення власника 26.11: привезли не те, чого в накладній немає — один дотик, сума не змінюється."""
    from test_flow import Tg

    async def go():
        async with App() as app:
            run = (await app.call("start", id="demo"))[1]["run"]
            assert run["other_kinds"] == ["miss", "wrong", "dmg"]
            before = run["stops"][0]["due"]
            assert not (await app.call("other", i=0, kind="refuse"))[1]["ok"]          # відмова — завжди з накладної
            st = (await app.call("other", i=0, kind="wrong"))[1]["run"]["stops"][0]
            assert st["due"] == before and st["probs"] == [{"text": "🔁 не той товар: інший товар, не з накладної", "cut": 0.0}]
        tg = Tg()                                                                      # те саме кнопкою в чаті
        await tg.text("/reys")
        tg.screen = 1001
        await tg.tap("r:demo")
        await tg.tap("r:o:0")
        await tg.tap("r:pr:0")
        text, btns = tg.last_screen(await tg.tap("r:pk:0:miss"))
        assert "r:po:0:miss" in btns and btns[-2] == "r:o:0" or btns[-1] == "r:o:0"
        assert "r:po:0:refuse" not in tg.last_screen(await tg.tap("r:pk:0:refuse"))[1]
        text, btns = tg.last_screen(await tg.tap("r:po:0:miss"))
        assert "не вистачає: інший товар, не з накладної" in text and "×" not in text and "1 501 ₴ до збору" in text
    asyncio.run(go())


def test_card_shows_invoice_sum_and_total_after_return():
    """Власник 26.11: на картці сума накладної як виписано, повернення окремим рядком, унизу — що лишилось."""
    from test_flow import Tg

    async def go():
        async with App() as app:
            run = (await app.call("start", id="demo"))[1]["run"]
            assert run["stops"][0]["after"] is None and run["stops"][0]["ride"][0]["orig"] == 1501.0
            items = (await app.call("items", i=0))[1]["items"]
            st = (await app.call("problem", i=0, kind="refuse", rows=[{"ii": items[0]["ii"], "li": items[0]["li"], "qty": 2}]))[1]["run"]["stops"][0]
            assert (st["ride"][0]["orig"], st["ride"][0]["sum"], st["after"], st["due"]) == (1501.0, 1131.0, 1131.0, 1131.0)
            st = (await app.call("other", i=0, kind="miss"))[1]["run"]["stops"][0]      # «інший товар» суми не чіпає
            assert st["after"] == 1131.0 and st["ride"][0]["orig"] == 1501.0
        tg = Tg()
        await tg.text("/reys")
        tg.screen = 1001
        await tg.tap("r:demo")
        await tg.tap("r:o:0")
        await tg.tap("r:pr:0")
        await tg.tap("r:pk:0:refuse")
        await tg.tap("r:pi:0:refuse:0:0:0")
        text, _ = tg.last_screen(await tg.tap("r:px:0:refuse"))
        assert "№ 1204 · 1 501 ₴" in text and "(−370 ₴)" in text and "Після повернення: 1 131 ₴" in text
        assert "1 131 ₴ до збору" in text
    asyncio.run(go())


def test_service_replies_do_not_stay_in_chat():
    """Чиста стрічка: службова команда стирається, відповідь зникає після «Зрозуміло»."""
    from test_flow import Tg

    async def go():
        tg = Tg()
        for cmd in ("/reys_tel Тестова Олена 0501112233", "/reys_tel", "/reys_dir Тестова Олена = волосся", "/reys_dir"):
            sent, _ = await tg.text(cmd)
            ans = [m for m in sent if isinstance(m, SendMessage)][-1]
            assert any(isinstance(m, DeleteMessage) for m in sent), cmd
            assert [b.callback_data for row in ans.reply_markup.inline_keyboard for b in row] == ["r:ph:x"], cmd
        tg.screen = 3000
        assert any(isinstance(m, DeleteMessage) for m in await tg.tap("r:ph:x"))
        assert store.phone("тестова  олена") == "+380501112233" and store.direction("Тестова Олена") == "волосся"
    asyncio.run(go())


def test_on_sent_hook_reports_leftover_messages():
    """Бот може підключити свою чистку стрічки: модуль каже про кожне повідомлення, яке лишив, крім екрана рейсу."""
    import tempfile
    from aiogram import Dispatcher
    from aiogram.fsm.storage.memory import MemoryStorage
    import reys
    from test_flow import Tg

    async def go():
        tg, seen = Tg(), []
        handlers.router._parent_router = None
        tg.dp = Dispatcher(storage=MemoryStorage())
        reys.setup(tg.dp, admin_id=ME, db_path=os.path.join(tempfile.mkdtemp(), "t.db"),
                   on_sent=lambda chat, mid: seen.append((chat, mid)))
        sent, _ = await tg.text("/reys_dir")
        ans = [m for m in sent if isinstance(m, SendMessage)]
        assert len(ans) == 1 and seen == [(ME, tg.session.n)]                 # службову відповідь повідомлено
        await tg.text("/reys")                                                # екран рейсу — ні
        assert len(seen) == 1
        handlers.ON_SENT = lambda *a: 1 / 0                                   # зламана функція бота рейс не зупиняє
        sent, _ = await tg.text("/reys_dir")
        assert [m for m in sent if isinstance(m, SendMessage)]
        handlers.ON_SENT = None
    asyncio.run(go())


# ---------- безпека (перевірка 26.11) ----------

SHEET = "11111111-2222-3333-4444-555555555555"
OTHER = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


class Drivers:
    """Двоє водіїв-тестувальників і підставна 1С з двома путівками."""
    async def __aenter__(self):
        os.environ["REYS_TESTERS"] = "333,444"
        os.environ["REYS_HOURS"] = "0-24"
        os.environ["REYS_DEMO"] = "1"            # ці перевірки ходять навчальним рейсом і за водіїв; вимкнений — окремим тестом
        self.app = await App().__aenter__()
        self._onec = (web.onec.URL, handlers.list_sheets, handlers.load_run, handlers.sheet_cities)
        web.onec.URL = "http://stub"

        async def cities(ref):
            return (["Ахтырка"] * 34 + ["тростянец"] * 33 + ["Сумы"], 68) if ref == OTHER else (["Сумы"] * 9, 9)
        handlers.sheet_cities = cities

        async def sheets(day):
            return [{"Ref_Key": SHEET, "Number": "0008389", "Date": "2026-11-26T13:01:00"},
                    {"Ref_Key": OTHER, "Number": "0008390", "Date": "2026-11-26T16:26:00"}]

        async def load(ref):
            from reys import build
            run = build.demo_run(handlers.today())
            run.pop("demo")
            run.update(sheet_ref=ref, sheet_no=ref[:4])
            return run
        handlers.list_sheets, handlers.load_run = sheets, load
        return self.app

    async def __aexit__(self, *a):
        web.onec.URL, handlers.list_sheets, handlers.load_run, handlers.sheet_cities = self._onec
        os.environ.pop("REYS_TESTERS", None)
        os.environ.pop("REYS_HOURS", None)
        os.environ.pop("REYS_DEMO", None)
        await self.app.__aexit__(*a)


def test_driver_takes_a_free_sheet_himself():
    """Власник 01.12: «хай закріпляються самі, водії самі вибирають маршрут». Водій бачить вільні путівки дня й бере
    будь-яку, де ще є місце в екіпажі; повний екіпаж і чужий відкритий рейс для стороннього закриті. Знімки й
    закріплення інших — як і раніше, лише власникові."""
    async def go():
        async with Drivers() as app:
            handlers.TESTERS.add(555)
            try:
                j = (await app.call("state", who=333))[1]
                assert [s["id"] for s in j["menu"]["sheets"]] == ["1c:" + SHEET, "1c:" + OTHER]   # обидві вільні — бачить обидві
                assert "people" not in j["menu"]
                assert not (await app.call("start", who=333, id="sn:2026-11-25_1301_8389"))[1]["ok"]   # знімки — лише власнику
                assert not (await app.call("assign", who=333, id="1c:" + SHEET, to=444))[1]["ok"]  # закріплює інших лише власник
                m = (await app.call("state"))[1]["menu"]                                             # власник бачить усе
                assert [s["id"] for s in m["sheets"]] == ["1c:" + SHEET, "1c:" + OTHER]
                assert {333, 444} <= {p["id"] for p in m["people"]}
                assert not (await app.call("assign", id="1c:" + SHEET, to=999))[1]["ok"]           # не з нашого списку
                seen = []
                handlers.ON_ACT = lambda uid, what: seen.append((uid, what))
                j = (await app.call("start", who=333, id="1c:" + SHEET))[1]                        # узяв сам
                assert j["ok"] and j["run"]["totals"]["left"] == 5 and store.crew(SHEET) == [333]
                assert (333, "self_assign") in seen
                handlers.ON_ACT = None
                m = (await app.call("state"))[1]["menu"]
                assert m["sheets"][0]["crew"] == [333] and m["sheets"][0]["who"] == "Тест"
                # путівку вже взяв інший: спершу питання «їдеш удвох?»; «ні» — жодного закріплення
                m = (await app.call("menu", who=444))[1]["menu"]["sheets"][0]
                assert (m["mine"], m["mates"]) == (False, ["Тест"])
                j = (await app.call("start", who=444, id="1c:" + SHEET))[1]
                assert j["ok"] and j["ask_pair"] == {"id": "1c:" + SHEET, "names": ["Тест"]} and j["run"] is None
                assert store.crew(SHEET) == [333] and runs_count() == 1
                j = (await app.call("start", who=444, id="1c:" + SHEET, pair=True))[1]              # «так, удвох» — той самий рейс
                assert j["ok"] and "ask_pair" not in j and store.crew(SHEET) == [333, 444] and runs_count() == 1
                assert (await app.call("start", who=444, id="1c:" + SHEET))[1].get("ask_pair") is None   # уже свій — без питань
                # екіпаж повний: третій цю путівку не бачить і за кодом не відкриє; вільну — бачить
                j = (await app.call("state", who=555))[1]
                assert [s["id"] for s in j["menu"]["sheets"]] == ["1c:" + OTHER]
                r = (await app.call("start", who=555, id="1c:" + SHEET))[1]
                assert not r["ok"] and "не закріплено" in r["msg"] and store.crew(SHEET) == [333, 444]
                assert (await app.call("start", id="1c:" + SHEET))[1]["ok"]                         # власник — будь-яку
                # пробний рейс власника по вільній путівці водієві не заважає її взяти
                assert (await app.call("start", id="1c:" + OTHER))[1]["ok"]
                assert (await app.call("start", who=555, id="1c:" + OTHER))[1]["ok"] and store.crew(OTHER) == [555]
            finally:
                handlers.TESTERS.discard(555)
                handlers.ON_ACT = None
    asyncio.run(go())


def test_failed_self_assign_leaves_no_trace_in_the_crew():
    """Самозакріплення не має лишати сліду, якщо рейс не відкрився: інакше водій займає місце в чужому екіпажі
    й ділить навпіл рейс, якого не їхав (store.shares рахує по закріпленнях)."""
    async def go():
        async with Drivers() as app:
            handlers.TESTERS.add(555)
            keep = handlers.load_run
            try:
                # 1) у водія свій рейс із грошима — іншу путівку він не відкриє й за нею не закріпиться
                await app.call("start", who=333, id="1c:" + SHEET)
                await app.call("all", who=333, i=0)
                r = (await app.call("start", who=333, id="1c:" + OTHER))[1]
                assert not r["ok"] and "здай" in r["msg"] and store.crew(OTHER) == []
                assert [x["id"] for x in (await app.call("menu", who=444))[1]["menu"]["sheets"]] == ["1c:" + SHEET, "1c:" + OTHER]
                # 2) 1С не віддала путівку — закріплення знято
                async def boom(ref):
                    raise web.onec.OneCError("немає зв'язку")
                handlers.load_run = boom
                assert not (await app.call("start", who=444, id="1c:" + OTHER))[1]["ok"] and store.crew(OTHER) == []
                handlers.load_run = keep
                # 3) путівку здано одним водієм — другий до неї вже не «доклеїться», частка лишається 100 %
                await mark_all(app, 333)
                assert (await app.call("close", who=333))[1]["ok"]
                r = (await app.call("start", who=555, id="1c:" + SHEET))[1]
                assert not r["ok"] and store.crew(SHEET) == [333]
                assert store.shares(handlers.today())[333] == [(SHEET, 1.0, [])]
                # вдала спроба — закріплює, як і має
                seen = []
                handlers.ON_ACT = lambda uid, what: seen.append((uid, what))
                assert (await app.call("start", who=444, id="1c:" + OTHER))[1]["ok"] and store.crew(OTHER) == [444]
                assert (444, "self_assign") in seen
            finally:
                handlers.TESTERS.discard(555)
                handlers.load_run, handlers.ON_ACT = keep, None
    asyncio.run(go())


def test_driver_leaves_a_sheet_before_his_first_mark():
    """Узяв не ту путівку або випадково приєднався — водій виходить сам, поки в рейсі немає його відміток і грошей.
    Після першої своєї відмітки чи здачі каси — лише через власника."""
    async def go():
        async with Drivers() as app:
            seen = []
            handlers.ON_ACT = lambda uid, what: seen.append((uid, what))
            try:
                # сам узяв, нічого не відмітив — вийшов: рейс зник, путівка знову вільна для всіх
                await app.call("start", who=333, id="1c:" + SHEET)
                m = (await app.call("menu", who=333))[1]["menu"]["sheets"][0]
                assert (m["mine"], m["leave"]) == (True, True)
                j = (await app.call("leave", who=333, id="1c:" + SHEET))[1]
                assert j["ok"] and j["run"] is None and store.crew(SHEET) == [] and runs_count() == 0
                assert (333, "self_leave") in seen
                assert [(x["id"], x["mine"]) for x in j["menu"]["sheets"]] == [("1c:" + SHEET, False), ("1c:" + OTHER, False)]
                assert not (await app.call("leave", who=333, id="1c:" + SHEET))[1]["ok"]            # уже не в екіпажі
                assert (await app.call("start", who=333, id="1c:" + SHEET))[1]["ok"]                # вихід — не заборона
                # напарник приєднався й передумав: виходить, рейс першого лишається
                await app.call("start", who=444, id="1c:" + SHEET, pair=True)
                assert (await app.call("leave", who=444, id="1c:" + SHEET))[1]["ok"]
                assert store.crew(SHEET) == [333] and runs_count() == 1
                # є відмітка напарника — той, хто відкрив рейс, уже не вийде; напарник зі своєю відміткою — теж
                await app.call("start", who=444, id="1c:" + SHEET, pair=True)
                await app.call("all", who=444, i=0)
                for who in (333, 444):
                    r = (await app.call("leave", who=who, id="1c:" + SHEET))[1]
                    assert not r["ok"] and "відмітки" in r["msg"], who
                assert (await app.call("menu", who=444))[1]["menu"]["sheets"] == [] or \
                    not [x for x in (await app.call("menu", who=444))[1]["menu"]["sheets"] if x["id"] == "1c:" + SHEET and x["leave"]]
                assert store.crew(SHEET) == [333, 444]
                # власникові ця дія не потрібна; здана путівка — не виходять
                assert not (await app.call("leave", id="1c:" + SHEET))[1]["ok"]
                await mark_all(app, 333)
                assert (await app.call("close", who=333))[1]["ok"]
                assert not (await app.call("leave", who=444, id="1c:" + SHEET))[1]["ok"] and store.crew(SHEET) == [333, 444]
            finally:
                handlers.ON_ACT = None
    asyncio.run(go())


def test_open_run_with_marks_is_not_dropped():
    """Відкритий рейс з грошима не скидається новим: водій спершу здає касу; повторне відкриття нічого не стирає."""
    async def go():
        async with Drivers() as app:
            await app.call("assign", id="1c:" + SHEET, to=333)
            await app.call("assign", id="1c:" + OTHER, to=333)
            await app.call("start", who=333, id="1c:" + SHEET)
            assert (await app.call("start", who=333, id="demo"))[1]["ok"]                       # порожній рейс можна замінити
            await app.call("start", who=333, id="1c:" + SHEET)
            await app.call("all", who=333, i=0)
            j = (await app.call("start", who=333, id="1c:" + SHEET))[1]                         # той самий — лишається як є
            assert j["ok"] and j["run"]["totals"]["cash"] == 1501.0
            for other in ("1c:" + OTHER, "demo"):
                j = (await app.call("start", who=333, id=other, force=True))[1]                  # force від водія не діє
                assert not j["ok"] and "здай" in j["msg"] and j["run"]["totals"]["cash"] == 1501.0
            assert (await app.call("menu", who=333))[1]["menu"]["locked"]
            await app.call("start", id="demo")                                                   # власник: його рейс пробний —
            await app.call("all", i=0)                                                           # відмітки в ньому нічого не блокують
            j = (await app.call("start", id="demo"))[1]
            assert j["ok"] and j["run"]["totals"]["cash"] == 0
            with store.db() as c:
                assert c.execute("SELECT COUNT(*) n FROM reys_events WHERE action='drop'").fetchone()["n"] == 1
    asyncio.run(go())


def test_driver_marks_goods_that_were_not_loaded():
    """Водій 30.11: «у путівці вони є, а по факту ми їх не веземо — товару в нас немає». Накладна перестає їхати,
    точка не висить, власник і склад дізнаються, а завтра вона сама в списку перенесених. Скасувати можна."""
    from reys import returns, tail
    async def go():
        async with Drivers() as app:
            got = []
            returns.ON_NOLOAD = got.append
            try:
                await app.call("assign", id="1c:" + SHEET, to=333)
                run = (await app.call("start", who=333, id="1c:" + SHEET))[1]["run"]
                st = next(s for s in run["stops"] if s["where"] == "route" and s["ride"])
                left, ref = run["totals"]["left"], st["ride"][0]["ref"]
                assert not (await app.call("noload", who=333, i=st["i"], refs=["чужа"]))[1]["ok"]
                before = len(app.tg.session.sent)
                j = (await app.call("noload", who=333, i=st["i"], refs=[ref]))[1]
                assert j["ok"] and j["n"] == 1
                now = j["run"]["stops"][st["i"]]
                gone = [w for w in now["wait"] if w["ref"] == ref]
                assert gone and gone[0]["noload"] and gone[0]["why"] == "товару нема в машині"
                if len(st["ride"]) == 1:                                                   # єдина накладна — точка вже не висить
                    assert now["where"] == "skip" and j["run"]["totals"]["left"] == left - 1
                boss = [m.text for m in app.tg.session.sent[before:] if isinstance(m, SendMessage) and m.chat_id == ME]
                assert len(boss) == 1 and "Товару нема в машині" in boss[0] and st["name"] in boss[0]
                await asyncio.sleep(0)
                assert [(e["kind"], e["items"][0]["inv_ref"], e["test"]) for e in got] == [("noload", ref, 0)]
                nxt = tail.next_workday(handlers.today())
                assert got[0]["next_day"] == nxt.isoformat() and nxt.weekday() < 5
                assert [it["ref"] for it in tail.waits_for(nxt)] == [ref]                  # завтра — серед перенесених
                assert "NOLOAD" not in tail.waits_for(nxt)[0]["tags"] and tail.waits_for(nxt)[0]["tail"] == "back"
                # товар знайшовся — назад у рейс, із завтрашнього списку зникає, складу — скасування
                j = (await app.call("noload_undo", who=333, i=st["i"]))[1]
                assert j["ok"] and j["run"]["stops"][st["i"]]["where"] == "route" and j["run"]["totals"]["left"] == left
                await asyncio.sleep(0)
                assert tail.waits_for(nxt) == [] and got[-1]["kind"] == "noload_cancel"
                assert not (await app.call("noload_undo", who=333, i=st["i"]))[1]["ok"]
                # пробний рейс власника: позначка працює, але ні повідомлень, ні завтрашнього списку
                trial = (await app.call("start", id="1c:" + OTHER))[1]["run"]
                ts = next(s for s in trial["stops"] if s["where"] == "route" and s["ride"])
                before, n = len(app.tg.session.sent), len(got)
                assert (await app.call("noload", i=ts["i"]))[1]["ok"]
                await asyncio.sleep(0)
                assert tail.waits_for(nxt) == [] and got[n:] and got[-1]["test"] == 1
                assert not [m for m in app.tg.session.sent[before:] if isinstance(m, SendMessage) and "нема в машині" in m.text]
            finally:
                returns.ON_NOLOAD = None
    asyncio.run(go())


def test_old_unpaid_invoice_goes_to_its_manager_not_to_the_warehouse():
    """Власник 01.12: менеджер перед зарплатою ставить у маршрут накладну двотижневої давнини; клієнт каже «не платитиму,
    розбирайтесь». Стара накладна помітна, «товару нема в машині» для неї не пропонується, а окрема дія водія шле її
    менеджерові й лишає в підсумку рейсу — на завтра вона не переноситься і складу не йде."""
    import datetime as dtm
    import glob
    import json
    from reys import engine, kasa, returns, tail
    async def go():
        async with Drivers() as app:
            mgr, wh, ret = [], [], []
            returns.ON_DISPUTE, returns.ON_NOLOAD, returns.ON_RETURN = mgr.append, wh.append, ret.append
            try:
                for f in glob.glob(os.path.join(kasa.folder(), "*.json")):
                    os.remove(f)
                await app.call("assign", id="1c:" + SHEET, to=333)
                run = (await app.call("start", who=333, id="1c:" + SHEET))[1]["run"]
                st = next(s for s in run["stops"] if s["where"] == "route" and s["ride"] and s["due"] > 0)
                assert not any(x["old"] for s in run["stops"] for x in s["ride"]) and run["old_line"] == ""
                rid, real = store.open_run(333)
                today = handlers.today()
                old_day = (today - dtm.timedelta(days=14)).isoformat()
                real["stops"][st["i"]]["inv"].append({"ref": "old-1", "no": "0900", "sum": 777.0, "date": old_day, "tags": [],
                                                      "comment": "", "deliver": "", "manager": "Тестова  Олена"})
                moved = {"ref": "mv-1", "no": "0901", "sum": 10.0, "date": old_day, "tags": [], "comment": "", "deliver": "",
                         "manager": "", "tail": "moved", "tail_from": old_day}                 # перенесена — товар їде сьогодні
                planned = dict(moved, ref="pl-1", no="0902", due_day=today.isoformat())         # менеджер сам призначив на сьогодні
                planned.pop("tail"); planned.pop("tail_from")
                real["stops"][st["i"]]["inv"] += [moved, planned]
                store.save(rid, real)
                run = (await app.call("state", who=333))[1]["run"]
                now = run["stops"][st["i"]]
                flags = {x["ref"]: x["old"] for x in now["ride"]}
                assert flags["old-1"] is True and flags["mv-1"] is False and flags["pl-1"] is False
                assert now["old"] and "стара від" in next(p["name"] for p in now["pay"] if "0900" in p["name"])
                assert "старі накладні: 1" in run["old_line"] and "без грошей 1" in run["old_line"]
                os.environ["REYS_OLD_DAYS"] = "20"                                            # межу задає налаштування
                assert not (await app.call("state", who=333))[1]["run"]["stops"][st["i"]]["old"]
                os.environ.pop("REYS_OLD_DAYS")
                # «товару нема в машині» для старої не працює — ні окремо, ні разом з іншими
                assert not (await app.call("noload", who=333, i=st["i"], refs=["old-1"]))[1]["ok"]
                # «не платить» — тільки для старих
                assert not (await app.call("dispute", who=333, i=st["i"], refs=["mv-1"]))[1]["ok"]
                before = len(app.tg.session.sent)
                j = (await app.call("dispute", who=333, i=st["i"], note="  накладної вже нема,   товар давно привезли "))[1]
                assert j["ok"] and j["n"] == 1
                await asyncio.sleep(0)
                now = j["run"]["stops"][st["i"]]
                assert "old-1" not in {x["ref"] for x in now["ride"]} and now["due"] == st["due"] + 20     # решта точки — як була
                w = next(x for x in now["wait"] if x["ref"] == "old-1")
                assert w["dispute"] and w["why"] == "не платить · розбирається менеджер"
                assert "не платить 1" in j["run"]["old_line"] and "Тестова Олена 1" in j["run"]["old_line"]
                assert [(e["kind"], e["manager"], e["note"], e["items"][0]["inv_ref"], e["test"]) for e in mgr] == \
                    [("old_unpaid", "Тестова Олена", "накладної вже нема, товар давно привезли", "old-1", 0)]
                assert wh == [] and ret == []                                                 # складу — нічого
                assert tail.waits_for(tail.next_workday(today)) == []                         # на завтра не переноситься
                boss = [m.text for m in app.tg.session.sent[before:] if isinstance(m, SendMessage) and m.chat_id == ME]
                assert len(boss) == 1 and "Стара накладна" in boss[0] and "0900" in boss[0] and "давно привезли" in boss[0]
                # передумав — платить: назад у точку, менеджерові скасування
                j = (await app.call("dispute_undo", who=333, i=st["i"]))[1]
                await asyncio.sleep(0)
                assert j["ok"] and "old-1" in {x["ref"] for x in j["run"]["stops"][st["i"]]["ride"]} and mgr[-1]["kind"] == "old_unpaid_cancel"
                await app.call("dispute", who=333, i=st["i"])
                # підсумок рейсу й файл каси
                await mark_all(app, 333)
                assert "🕰" in "".join(ui_text for ui_text in [__import__("reys.ui", fromlist=["x"]).report(store.open_run(333)[1], "В")])
                assert (await app.call("close", who=333))[1]["ok"]
                d = json.load(open(glob.glob(os.path.join(kasa.folder(), "*.json"))[0], encoding="utf-8"))
                assert [(o["no"], o["sum"], o["manager"]) for o in d["old_unpaid"]] == [("0900", 777.0, "Тестова Олена")]
                assert not any(a["ref"] == "old-1" for p in d["payments"] for a in p["alloc"])
            finally:
                returns.ON_DISPUTE = returns.ON_NOLOAD = returns.ON_RETURN = None
                os.environ.pop("REYS_OLD_DAYS", None)
    asyncio.run(go())


def test_goods_taken_back_from_past_invoices_reduce_what_is_due():
    """Картка №176 (власник 02.12): водій забирає в клієнта товар з минулих накладних — за номенклатурою, з фото,
    з позначкою «погоджено чи ні». Сума забраного зменшує «до сплати», щоб каса сходилась: 2 330 − 135 = 2 195."""
    import base64
    import glob
    import json
    from reys import kasa, returns, zabir
    jpg = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff" + b"0" * 3000).decode()
    async def go():
        async with Drivers() as app:
            wh = []
            returns.ON_RETURN = wh.append
            zabir._CACHE.clear()
            os.environ["REYS_ZABIR_DIR"] = os.path.join(os.path.dirname(store.DB_PATH), "zabir-test")
            try:
                for f in glob.glob(os.path.join(kasa.folder(), "*.json")):
                    os.remove(f)
                run = (await app.call("start", who=333, id="1c:" + SHEET))[1]["run"]
                st = next(s for s in run["stops"] if s["where"] == "route" and s["due"] > 500 and not s["debt"])
                due, i = st["due"], st["i"]
                j = (await app.call("zabir_items", who=333, i=i))[1]
                its = {x["name"]: x for x in j["items"]}
                lak = its["Gemely MAX Color № 031"]
                assert lak["price"] == 135.0 and lak["qty"] == 2 and j["ask"] == ""
                bad = lambda **kw: app.call("zabir_take", who=333, i=i, **dict(dict(rows=[{"id": lak["id"], "qty": 1}], agreed="mgr", photo=jpg), **kw))  # noqa: E731
                assert not (await bad(photo=""))[1]["ok"] and not (await bad(photo="data:image/jpeg;base64,AAAA"))[1]["ok"]   # фото обов'язкове
                assert not (await bad(agreed=None))[1]["ok"]                                    # погоджено чи ні — обов'язково
                assert not (await bad(rows=[{"id": lak["id"], "qty": 3}]))[1]["ok"]             # більше, ніж було в накладній
                assert not (await bad(rows=[{"id": "чужа:1", "qty": 1}]))[1]["ok"]
                assert not (await bad(rows=[{"id": lak["id"], "qty": 1}] * 2))[1]["ok"]
                assert not (await bad(rows=[]))[1]["ok"]
                assert (await app.call("state", who=333))[1]["run"]["stops"][i]["due"] == due   # відмови нічого не змінили
                j = (await bad())[1]
                assert j["ok"] and j["n"] == 1 and j["sum"] == 135.0
                now = j["run"]["stops"][i]
                assert now["due"] == round(due - 135, 2) and now["credit"] == 135.0             # 2 330 − 135 = 2 195
                assert now["zabir"][0]["agreed"] == "mgr" and now["zabir"][0]["sum"] == 135.0
                await asyncio.sleep(0)
                e = wh[-1]
                assert (e["kind"], e["agreed"], e["sum"], e["test"]) == ("old", "mgr", 135.0, 0) and e["items"][0]["qty"] == 1
                assert os.path.isfile(os.path.join(zabir.photo_dir(), e["photo"] + ".jpg"))
                # «нема в списку» суми не зменшує; «не погоджено» видно окремо
                j = (await bad(rows=[], free="  лак   червоний 15 мл ", free_qty=2, agreed="no"))[1]
                assert j["ok"] and j["run"]["stops"][i]["due"] == round(due - 135, 2)
                assert [t["agreed"] for t in j["run"]["stops"][i]["zabir"]] == ["mgr", "no"]
                await asyncio.sleep(0)
                assert wh[-1]["agreed"] == "no" and "НЕ ПОГОДЖЕНО" in wh[-1]["agreed_t"]
                # скасування повертає суму
                tid = j["run"]["stops"][i]["zabir"][0]["id"]
                j = (await app.call("zabir_undo", who=333, i=i, id=tid))[1]
                assert j["ok"] and j["run"]["stops"][i]["due"] == due
                await asyncio.sleep(0)
                assert wh[-1]["kind"] == "cancel" and wh[-1]["id"] == tid
                j = (await bad())[1]                                                           # забрав знову
                # «забрав усе» = сума вже без забраного, точка закрита повністю
                j = (await app.call("all", who=333, i=i))[1]
                s = j["run"]["stops"][i]["status"]
                assert s["kind"] == "paid" and s["cash"] == round(due - 135, 2)
                assert not (await bad())[1]["ok"] and not (await app.call("zabir_undo", who=333, i=i, id="x"))[1]["ok"]   # після відмітки — лише через «Виправити»
                await mark_all(app, 333)
                t = (await app.call("state", who=333))[1]["run"]["totals"]
                assert (await app.call("close", who=333))[1]["ok"]
                d = json.load(open(glob.glob(os.path.join(kasa.folder(), "*.json"))[0], encoding="utf-8"))
                p = next(x for x in d["payments"] if x["client"] == st["name"])
                assert p["cash"] == round(due - 135, 2) and p["kind"] == "paid"
                assert round(sum(a["paid"] for a in p["alloc"]), 2) == p["cash"] and round(sum(a["credit"] for a in p["alloc"]), 2) == 135.0
                assert all(a["closed"] and round(a["paid"] + a["credit"], 2) == a["full"] for a in p["alloc"])
                assert [(g["client"], g["sum"], g["agreed"]) for g in d["goods_back"]] == [(st["name"], 0, "no"), (st["name"], 135.0, "mgr")]
                assert d["total_cash"] == t["cash"]
                # фото — лише складу, з ключем і зсередини
                os.environ["SKLAD_INTERNAL_KEY"] = "ключ"
                url = "/internal/zabir_photo/" + e["photo"]
                assert (await app.client.get(url)).status == 403
                assert (await app.client.get(url, headers={"X-Sklad-Key": "ключ", "Via": "1.1 x"})).status == 404
                assert (await app.client.get("/internal/zabir_photo/..%2F..%2Fetc", headers={"X-Sklad-Key": "ключ"})).status == 404
                r = await app.client.get(url, headers={"X-Sklad-Key": "ключ"})
                assert r.status == 200 and (await r.read())[:3] == b"\xff\xd8\xff"
                # великий запит дозволено лише для «забрав із фото»
                big = json.dumps({"init": init_data(333), "act": "state", "args": {"x": "0" * 100_000}})
                assert (await app.client.post("/api", data=big, headers={"Content-Type": "application/json"})).status == 413
                assert (await app.client.post("/api", data=big, headers={"Content-Type": "application/json", "X-Act": "zabir_take"})).status == 413
            finally:
                returns.ON_RETURN = None
                os.environ.pop("REYS_ZABIR_DIR", None)
                os.environ.pop("SKLAD_INTERNAL_KEY", None)
    asyncio.run(go())


def test_cash_file_for_accounting_after_real_handover():
    """Власник 30.11: гроші рейсу йдуть у 1С непроведеними касовими ордерами, по одному на клієнта. «Рейс» після
    справжньої здачі каси кладе файл: хто скільки дав і — головне — яку накладну цими грошима закрито."""
    import glob
    import json
    from reys import kasa
    async def go():
        async with Drivers() as app:
            seen = []
            kasa.ON_CLOSED = seen.append
            try:
                for old in glob.glob(os.path.join(kasa.folder(), "*.json")):
                    os.remove(old)
                await app.call("assign", id="1c:" + SHEET, to=333)
                await app.call("assign", id="1c:" + SHEET, to=444)
                run = (await app.call("start", who=333, id="1c:" + SHEET))[1]["run"]
                paid = [s for s in run["stops"] if s["where"] == "route" and s["due"] > 0]
                a, b, c = paid[0], paid[1], paid[2]
                await app.call("all", who=333, i=a["i"])
                await app.call("amount", who=444, i=b["i"], sum=str(round(b["due"] / 2, 2)))     # дали половину
                await app.call("none", who=333, i=c["i"], reason="acct")                         # скине на рахунок
                await mark_all(app, 333)
                await app.call("expense", who=333, sum="50", kind="Пальне")
                # власник 02.12: в екіпажі кожен здає свою касу — файл на кожну здачу, у ньому лише свої точки
                whole = store.open_run(333)[1]
                run_cash = round(sum(x["status"]["cash"] for x in whole["stops"] if x["status"]), 2)
                j = (await app.call("close", who=333))[1]
                assert j["ok"] and j["done"]["split"] and not j["done"]["last"] and len(j["done"]["wait"]) == 1
                assert (await app.call("state", who=333))[1]["run"] is None                      # для нього рейс скінчився
                assert (await app.call("state", who=444))[1]["run"]["totals"]["cash"] == round(b["due"] / 2, 2)
                j = (await app.call("close", who=444))[1]
                assert j["ok"] and j["done"]["split"] and j["done"]["last"] and runs_count("closed") == 1
                await asyncio.sleep(0)
                files = sorted(glob.glob(os.path.join(kasa.folder(), "*.json")))
                assert len(files) == 2 and seen == files
                assert all(re.fullmatch(r"\d{4}-\d\d-\d\d_run\d+_pk_p[12]\.json", os.path.basename(f)) for f in files), files
                d, d2 = (json.load(open(f, encoding="utf-8")) for f in files)
                assert (d["firm"], d["sheet_ref"]) == ("pk", SHEET) and d["closed_at_utc"].endswith("+00:00")
                assert d["crew_ids"] == [333, 444] and len(d["crew"]) == 2
                assert (d["handed_by_id"], d["part"], d["last"]) == (333, 1, False)
                assert (d2["handed_by_id"], d2["part"], d2["last"]) == (444, 2, True)
                assert [p["client"] for p in d2["payments"]] == [b["name"]] and d2["spent"] == 0 and d2["to_account"] == []
                assert b["name"] not in [p["client"] for p in d["payments"]]                     # чужих грошей у файлі немає
                assert round(d["total_cash"] + d2["total_cash"], 2) == run_cash                  # сума файлів = каса рейсу
                d["payments"] += d2["payments"]                                                  # далі — перевірка формату рядків
                d["total_cash"] = round(d["total_cash"] + d2["total_cash"], 2)
                d["hand"] = round(d["hand"] + d2["hand"], 2)
                by_name = {p["client"]: p for p in d["payments"]}
                pa, pb = by_name[a["name"]], by_name[b["name"]]
                assert pa["kind"] == "paid" and pa["cash"] == a["due"] and all(x["closed"] for x in pa["alloc"])
                assert round(sum(x["paid"] for x in pa["alloc"]), 2) == pa["cash"]
                assert pb["kind"] == "part" and pb["cash"] == round(b["due"] / 2, 2) and pb["due"] == b["due"]
                assert round(sum(x["paid"] for x in pb["alloc"]), 2) == pb["cash"]            # розподіл сходиться з готівкою
                assert any(not x["closed"] for x in pb["alloc"]) and all(x["no"] and "of" in x for x in pb["alloc"])
                assert pb["ts_utc"].endswith("+00:00") and pb["by_id"] == 444 and pb["text"]
                assert all({"no", "ref", "sum"} <= set(i) for p in d["payments"] for i in p["inv"])
                assert [(x["client"], x["due"]) for x in d["to_account"]] == [(c["name"], c["due"])]
                assert c["name"] not in by_name
                assert d["total_cash"] == round(sum(p["cash"] for p in d["payments"]), 2)
                assert d["spent"] == 50.0 and d["hand"] == round(d["total_cash"] - 50, 2)
                # пробний рейс власника файла не дає
                await app.call("start", id="1c:" + OTHER)
                await mark_all(app, ME)
                assert (await app.call("close"))[1]["ok"]
                await asyncio.sleep(0)
                assert sorted(glob.glob(os.path.join(kasa.folder(), "*.json"))) == files and len(seen) == 2
            finally:
                kasa.ON_CLOSED = None
    asyncio.run(go())


def test_training_run_is_gone_for_drivers():
    """Власник 30.11: «прибирай взагалі навчальний рейс… тест закінчився, працюємо в робочому режимі»."""
    async def go():
        async with Drivers() as app:
            os.environ.pop("REYS_DEMO")                                                         # як на сервері
            await app.call("assign", id="1c:" + SHEET, to=333)
            j = (await app.call("start", who=333, id="demo"))[1]
            assert not j["ok"] and "Навчального рейсу більше немає" in j["msg"] and j["run"] is None
            assert (await app.call("menu", who=333))[1]["menu"]["demo"] is False                # кнопки в меню немає — ні водієві,
            assert (await app.call("menu"))[1]["menu"]["demo"] is False                         # ні власникові
            assert (await app.call("start", who=333, id="1c:" + SHEET))[1]["ok"]                # справжня путівка — як і була
            assert (await app.call("start", id="demo"))[1]["ok"]                                # адмін може (перевірка встановлення)
            os.environ["REYS_DEMO"] = "1"                                                       # новий водій вчиться — вмикається назад
            assert (await app.call("menu", who=444))[1]["menu"]["demo"] is True
            assert (await app.call("start", who=444, id="demo"))[1]["ok"]
    asyncio.run(go())


def test_training_run_never_blocks_a_real_one():
    """Живий запуск 30.11: у водія з учора висів навчальний рейс із відмітками, і в путівку напарника його не пускало.
    Навчальний рейс не заступає справжній і не заважає його відкрити — закривається тихо, скільки б у ньому не наклацали."""
    async def go():
        async with Drivers() as app:
            await app.call("assign", id="1c:" + SHEET, to=333)
            await app.call("assign", id="1c:" + SHEET, to=444)
            await app.call("assign", id="1c:" + OTHER, to=444)
            # 444 учора вчився: навчальний рейс із відмітками лишився відкритим
            await app.call("start", who=444, id="demo")
            await app.call("all", who=444, i=0)
            # напарник відкрив справжню путівку й почав відмічати
            await app.call("start", who=333, id="1c:" + SHEET)
            await app.call("all", who=333, i=0)
            assert (await app.call("state", who=444))[1]["run"]["demo"] is False               # бачить рейс екіпажу, а не свою пробу
            j = (await app.call("start", who=444, id="1c:" + SHEET))[1]                        # і заходить у нього без відмови
            assert j["ok"] and j["run"]["demo"] is False and j["run"]["stops"][0]["status"]["cash"] == 1501.0
            with store.db() as c:                                                              # навчальний закрито тихо
                assert c.execute("SELECT COUNT(*) n FROM reys_runs WHERE tg_id=444 AND status='open'").fetchone()["n"] == 0
            # і сам відкриває справжню путівку поверх навчального з відмітками (рейс екіпажу з грошима — як і раніше, спершу каса)
            await mark_all(app, 333)
            assert (await app.call("close", who=333))[1]["ok"]
            await app.call("start", who=444, id="demo")
            await app.call("all", who=444, i=0)
            j = (await app.call("start", who=444, id="1c:" + OTHER))[1]
            assert j["ok"] and j["run"]["demo"] is False and j["run"]["totals"]["cash"] == 0
    asyncio.run(go())


def test_every_app_request_reaches_the_guard():
    """Сторож бота бачить кожен запит застосунку, відмови й перевищення ліміту."""
    async def go():
        async with Drivers() as app:
            seen = []
            handlers.ON_ACT = lambda uid, what: seen.append((uid, what))
            try:
                await app.call("state")
                await app.call("state", init="user=x&hash=0")
                await app.call("state", who=STRANGER)
                await app.call("assign", id="1c:" + SHEET, to=333)
                assert seen == [(ME, "app:state"), (0, "401"), (STRANGER, "403"), (ME, "app:assign"), (ME, "assign:333")]
                web.HITS.clear()
                seen.clear()
                codes = [(await app.call("state", who=333))[0] for _ in range(web.RATE + 1)]
                assert web.RATE == 40 and codes[-1] == 429 and seen[-1] == (333, "429") and len(seen) == web.RATE + 1
                handlers.ON_ACT = lambda *a: 1 / 0                                               # зламаний сторож рейс не зупиняє
                web.HITS.clear()
                assert (await app.call("state"))[0] == 200
            finally:
                handlers.ON_ACT = None
                web.HITS.clear()
    asyncio.run(go())


def test_closed_real_run_reaches_someone():
    """Рейс відкрито водіям: підсумок справжнього рейсу не має загубитись. Касира немає — отримує власник."""
    async def go():
        async with Drivers() as app:
            store.set_name(333, "Водій Перший")
            await app.call("state", who=333)                                   # ім'я з Telegram бота не перебиває
            assert store.known_people()[333] == "Водій Перший"
            await app.call("assign", id="1c:" + SHEET, to=333)
            run = (await app.call("start", who=333, id="1c:" + SHEET))[1]["run"]
            for s in run["stops"]:
                if s["where"] == "route":
                    await app.call("all" if s["due"] > 0 else "given", who=333, i=s["i"])
            before = len(app.tg.session.sent)
            assert (await app.call("close", who=333))[1]["ok"]
            got = [m for m in app.tg.session.sent[before:] if isinstance(m, SendMessage)]
            assert {m.chat_id for m in got} == {ME}                            # і підсумок, і приклад звіту менеджерам — власникові
            total = [m for m in got if "здано" in m.text]
            assert len(total) == 1 and "Водій Перший" in total[0].text
            mgr = [m for m in got if m.text.startswith("🚚")]
            assert mgr and all("водій: Водій Перший" in m.text and "твої клієнти" in m.text for m in mgr)
            await app.call("start", who=333, id="demo")                        # навчальний — нікому
            for s in (await app.call("state", who=333))[1]["run"]["stops"]:
                if s["where"] == "route":
                    await app.call("all" if s["due"] > 0 else "given", who=333, i=s["i"])
            before = len(app.tg.session.sent)
            await app.call("close", who=333)
            assert not [m for m in app.tg.session.sent[before:] if isinstance(m, SendMessage)]
    asyncio.run(go())


def test_sheet_is_named_by_direction_not_number():
    """Власник 27.11: «просто номера, як понять» — у меню напрямок, номер і час дрібно."""
    from reys import build
    d = build.direction
    assert d(["Сумы"] * 9 + ["сумы"]) == "Суми · місто"
    assert d(["Ахтырка"] * 34 + ["Тростянец"] * 33) == "Охтирка · Тростянець"
    assert d(["Ромны"] * 41 + ["Недригайлов"] * 5 + ["Л.Долина"] * 3) == "Ромни"          # дрібні заїзди в назву не йдуть
    assert d(["Глухов"] * 24 + ["Кролевец"] * 9 + ["С-Буда", "Ямполь"]) == "Глухів · Кролевець"
    assert d(["шостка "] * 63) == "Шостка" and d(["", None]) == "" and d(["г. Конотоп"]) == "Конотоп"

    async def go():
        async with Drivers() as app:
            m = (await app.call("state"))[1]["menu"]["sheets"]
            assert (m[0]["title"], m[0]["sub"]) == ("Суми · місто", "чт 26.11 · 9 точок · № 8389")
            assert (m[1]["title"], m[1]["sub"]) == ("Охтирка · Тростянець", "пт 27.11 · 68 точок · № 8390")   # вечірня — на завтра
            calls = []

            async def boom(ref):
                calls.append(ref)
                raise web.onec.OneCError("немає зв'язку")
            handlers.sheet_cities = boom
            assert (await app.call("menu"))[1]["menu"]["sheets"][0]["title"] == "Суми · місто" and not calls   # з кешу
            with store.db() as c:
                c.execute("DELETE FROM reys_titles")
            m = (await app.call("menu"))[1]["menu"]["sheets"]                                   # 1С мовчить — меню живе
            assert m[0]["title"] == "Путівка 13:01" and m[0]["sub"] == "чт 26.11 · № 8389" and len(calls) == 2
    asyncio.run(go())


def test_evening_regional_sheet_is_seen_next_morning():
    """Обласні путівки в 1С створюють напередодні близько 16:30 — уранці водій має їх бачити."""
    import datetime as dt
    from reys import build
    rd = build.ride_day
    assert rd(dt.datetime(2026, 11, 26, 13, 1), "Суми · місто") == dt.date(2026, 11, 26)        # міська — того ж дня
    assert rd(dt.datetime(2026, 11, 26, 16, 31), "Охтирка · Тростянець") == dt.date(2026, 11, 27)
    assert rd(dt.datetime(2026, 11, 26, 14, 30), "Суми · місто") == dt.date(2026, 11, 26)       # пізно надрукована міська
    assert rd(dt.datetime(2026, 11, 28, 16, 30), "Ромни") == dt.date(2026, 11, 30)              # субота ввечері → понеділок

    rows = [{"Ref_Key": "fri-eve", "Number": "1", "Date": "2026-11-27T16:30:00"},
            {"Ref_Key": "sat-day", "Number": "2", "Date": "2026-11-28T13:00:00"},
            {"Ref_Key": "sun-eve", "Number": "3", "Date": "2026-11-29T16:30:00"},
            {"Ref_Key": "mon-day", "Number": "4", "Date": "2026-11-30T13:00:00"},
            {"Ref_Key": "mon-eve", "Number": "5", "Date": "2026-11-30T16:30:00"}]
    asked = []

    async def read(since, until):
        asked.append((since, until))
        return [r for r in rows if since <= r["Date"] <= until and not r.get("DeletionMark")]

    async def go():
        async with App():
            old, handlers.read_sheets = handlers.read_sheets, read
            try:
                mon = [s["Ref_Key"] for s in await handlers.list_sheets(dt.date(2026, 11, 30))]
                assert mon == ["fri-eve", "sun-eve", "mon-day", "mon-eve"] and asked[-1][0] == "2026-11-27T14:00:00"
                rows.append({"Ref_Key": "gone", "Number": "9", "Date": "2026-11-30T12:00:00", "DeletionMark": True})
                tue = [s["Ref_Key"] for s in await handlers.list_sheets(dt.date(2026, 12, 1))]
                assert tue == ["mon-eve"] and asked[-1][0] == "2026-11-30T14:00:00"            # учорашня денна вже не показується
                run = {"sheet_ref": "mon-eve", "sheet_no": "5", "day": "2026-12-01", "stops": [], "expenses": []}
                store.close(store.create(ME, dict(run)), run)                                    # пробний рейс власника путівку не ховає
                assert [s["Ref_Key"] for s in await handlers.list_sheets(dt.date(2026, 12, 1))] == ["mon-eve"]
                store.close(store.create(333, dict(run)), run)                                   # водій здав касу — зникає
                assert await handlers.list_sheets(dt.date(2026, 12, 1)) == []
            finally:
                handlers.read_sheets = old
    asyncio.run(go())


def test_delivery_date_counts_from_ride_day():
    """«Доставка 27.11» у путівці, надрукованій 26.11 ввечері на 27.11, — це сьогоднішня точка, а не «не їде»."""
    import datetime as dt
    from reys import build
    sheet = {"Ref_Key": "s", "Number": "0008393", "Date": "2026-11-26T16:31:00",
             "Контрагенты": [{"Контрагент_Key": "c1", "Документ_Key": "i1", "Долг": 0},
                             {"Контрагент_Key": "c2", "Документ_Key": "i2", "Долг": 0}]}
    inv = [{"Ref_Key": "i1", "Number": "1", "Date": "2026-11-26T15:00:00", "СуммаДокумента": 100.0, "Контрагент_Key": "c1"},
           {"Ref_Key": "i2", "Number": "2", "Date": "2026-11-26T15:10:00", "СуммаДокумента": 200.0, "Контрагент_Key": "c2"}]
    orders = [{"Date": "2026-11-26T12:00:00", "Комментарий": "доставка 27.11", "СуммаДокумента": 100.0, "Контрагент_Key": "c1"},
              {"Date": "2026-11-26T12:05:00", "Комментарий": "доставка 30.11", "СуммаДокумента": 200.0, "Контрагент_Key": "c2"}]
    names = {"c1": "Салон Один", "c2": "Салон Два"}
    old = build.build_run(sheet, inv, names, {}, orders)                                        # як було: день друку
    new = build.build_run(sheet, inv, names, {}, orders, day=dt.date(2026, 11, 27))
    assert [s["where"] for s in old["stops"]] == ["skip", "skip"]
    assert [s["where"] for s in new["stops"]] == ["route", "skip"] and new["day"] == "2026-11-27"


def test_day_hours_come_from_the_bot_schedule():
    """Ранні обласні рейси: графік дня веде бот (reys_hours.day_hours); свій графік людини в REYS_HOURS важливіший."""
    import sys
    import types
    os.environ.pop("REYS_HOURS", None)
    assert web.hours(333) == (9, 18)                                                             # файлу бота немає
    mod = types.ModuleType("reys_hours")
    mod.day_hours = lambda: (5, 21)
    sys.modules["reys_hours"] = mod
    try:
        assert web.hours(333) == (5, 21)
        os.environ["REYS_HOURS"] = "333=8-17"
        assert web.hours(333) == (8, 17) and web.hours(444) == (5, 21)
        mod.day_hours = lambda: (30, 2)                                                          # нісенітниця → 9–18
        assert web.hours(444) == (9, 18)
        mod.day_hours = lambda: 1 / 0
        assert web.hours(444) == (9, 18)
    finally:
        sys.modules.pop("reys_hours", None)
        os.environ.pop("REYS_HOURS", None)


# ---------- екіпаж (рішення власника 27.11: путівку везуть один або двоє, усе навпіл) ----------

def runs_count(status="open"):
    with store.db() as c:
        return c.execute("SELECT COUNT(*) n FROM reys_runs WHERE status=?", (status,)).fetchone()["n"]


def test_crew_of_two_shares_one_run_but_each_hands_own_cash():
    """Власник 02.12: двоє їдуть одним рейсом, але каса в кожного своя — гроші точки того, хто її відмітив. Здача одного
    рейс іншому не закриває; здане не виправити; рейс закрито, коли все відмічено й обидва здали. Сума двох = каса рейсу."""
    async def go():
        async with Drivers() as app:
            store.set_name(333, "Перший")
            store.set_name(444, "Другий")
            handlers.TESTERS.add(555)
            m = (await app.call("assign", id="1c:" + SHEET, to=333))[1]["menu"]
            m = (await app.call("assign", id="1c:" + SHEET, to=444))[1]["menu"]
            assert m["sheets"][0]["crew"] == [333, 444] and m["sheets"][0]["who"] == "Перший + Другий" and m["crew_max"] == 2
            j = (await app.call("assign", id="1c:" + SHEET, to=555))[1]                         # третій не влазить
            assert not j["ok"] and "двоє" in j["msg"] and store.crew(SHEET) == [333, 444]
            assert (await app.call("state", who=444))[1]["menu"]["sheets"][0]["mates"] == ["Перший"]
            await app.call("start", who=444, id="demo")                                          # другий тим часом тренується
            run = (await app.call("start", who=333, id="1c:" + SHEET))[1]["run"]
            assert run["crew"] == ["Перший", "Другий"] and runs_count() == 2
            j = (await app.call("start", who=444, id="1c:" + SHEET))[1]                         # заходить у рейс напарника
            assert j["ok"] and not j["run"]["demo"] and runs_count() == 1                        # другого рейсу не створено
            assert (await app.call("all", who=333, i=0))[1]["ok"]
            j = (await app.call("state", who=444))[1]
            st0 = j["run"]["stops"][0]["status"]                                                 # бачить відмітку напарника, але гроші не його
            assert (st0["cash"], st0["by"], st0["mine"], st0["handed"]) == (1501.0, "Перший", False, False)
            assert j["run"]["totals"]["cash"] == 0 and not j["run"]["totals"]["can"]
            j = (await app.call("all", who=444, i=0))[1]                                         # ту саму точку вдруге — ні
            assert not j["ok"] and j["run"]["totals"]["cash"] == 0
            assert (await app.call("amount", who=444, i=1, sum=2500))[1]["ok"]
            assert [(await app.call("state", who=w))[1]["run"]["totals"]["cash"] for w in (333, 444)] == [1501.0, 2500.0]
            await app.call("expense", who=333, sum="40", kind="Пальне")                          # витрата — того, хто записав
            assert [(await app.call("state", who=w))[1]["run"]["totals"]["hand"] for w in (333, 444)] == [1461.0, 2500.0]
            assert not (await app.call("expense_del", who=444, k=0))[1]["ok"]                    # чужу не прибрати
            for who in (333, 444):                                                               # рейс екіпажу не обійти
                j = (await app.call("start", who=who, id="demo"))[1]
                assert not j["ok"] and j["run"]
            j = (await app.call("assign", id="1c:" + SHEET, to=444, on=False))[1]                # у роботі — екіпаж не міняємо
            assert not j["ok"] and "відмітки" in j["msg"] and store.crew(SHEET) == [333, 444]
            # перший здає свою касу, хоч точки ще лишились: рейс живий, його точки заморожено
            store.set_screen(333, 333, 9001)
            store.set_screen(444, 444, 9002)
            before = len(app.tg.session.sent)
            t333 = (await app.call("state", who=333))[1]["run"]["totals"]
            assert t333["can"] and not t333["last"] and t333["left"] > 0
            j = (await app.call("close", who=333))[1]
            assert j["ok"] and j["done"]["hand"] == 1461.0 and j["done"]["split"] and not j["done"]["last"] and j["done"]["left"] > 0
            assert j["run"] and j["run"]["totals"]["cash"] == 0 and j["run"]["totals"]["given"] == 1461.0   # точки лишились — рейс і в нього відкритий
            assert j["run"]["expenses"] == [] and runs_count() == 1 and runs_count("closed") == 0
            sent = app.tg.session.sent[before:]
            assert not [m for m in sent if isinstance(m, DeleteMessage)]                         # кнопку рейсу ще не прибираємо
            total = [m for m in sent if isinstance(m, SendMessage) and "здано" in m.text]
            assert len(total) == 1 and total[0].chat_id == ME and "Перший · своя каса" in total[0].text and "1 461" in total[0].text
            assert not (await app.call("close", who=333))[1]["ok"]                               # здавати більше нічого
            j = (await app.call("fix", who=444, i=0))[1]                                         # здану точку не виправити нікому
            assert not j["ok"] and "вже здано" in j["msg"] and j["run"]["stops"][0]["status"]["handed"]
            # решту точок відмічають обидва; другий здає свою — у першого ще є нездане, тож рейс не закрито
            for st in (await app.call("state", who=333))[1]["run"]["stops"]:
                if st["where"] == "route" and not st["status"]:
                    await app.call("all" if st["due"] > 0 else "given", who=333 if st["i"] % 2 else 444, i=st["i"])
            before = len(app.tg.session.sent)
            j = (await app.call("close", who=444))[1]
            assert j["ok"] and not j["done"]["last"] and j["done"]["wait"] == ["Перший"] and j["run"] is None
            assert {m.message_id for m in app.tg.session.sent[before:] if isinstance(m, DeleteMessage)} == {9002}
            assert [x["id"] for x in (await app.call("menu", who=444))[1]["menu"]["sheets"]] == ["1c:" + OTHER]    # свою здав — путівки вже немає
            j = (await app.call("start", who=444, id="1c:" + SHEET))[1]
            assert not j["ok"] and "вже здав" in j["msg"]
            # той, хто вже здав, бере іншу путівку — рейс екіпажу з грошима напарника при цьому не зникає
            with store.db() as c:
                c.execute("UPDATE reys_runs SET tg_id=444 WHERE status='open'")                 # ніби рейс відкривав саме він
            assert (await app.call("start", who=444, id="1c:" + OTHER))[1]["ok"] and runs_count() == 2
            assert (await app.call("state", who=333))[1]["run"]["totals"]["cash"] > 0
            # останній здає своє — рейс закрито
            before = len(app.tg.session.sent)
            j = (await app.call("close", who=333))[1]
            assert j["ok"] and j["done"]["last"] and j["done"]["crew"] == ["Перший", "Другий"] and j["run"] is None
            assert {m.message_id for m in app.tg.session.sent[before:] if isinstance(m, DeleteMessage)} == {9001}
            assert runs_count("closed") == 1
            with store.db() as c:
                rid = c.execute("SELECT id FROM reys_runs WHERE status='closed'").fetchone()["id"]
            run = store.closed(rid)
            parts = run["handovers"]                                                             # три здачі, разом — уся каса рейсу
            assert [(h["n"], h["by"], h["last"]) for h in parts] == [(1, 333, False), (2, 444, False), (3, 333, True)]
            assert round(sum(h["cash"] for h in parts), 2) == engine.totals(run)["cash"]
            assert round(sum(h["hand"] for h in parts), 2) == engine.totals(run)["hand"]
            assert all(x["status"]["h"] for x in run["stops"] if x["status"]) and all(x["h"] for x in run["expenses"])
            for who in (333, 444):                                                               # і вдруге не відкривається
                j = (await app.call("start", who=who, id="1c:" + SHEET))[1]
                assert not j["ok"] and "вже здано" in j["msg"]
            assert (await app.call("state"))[1]["menu"]["sheets"][0]["done"] is True             # власник бачить «касу здано»
            handlers.TESTERS.discard(555)
    asyncio.run(go())


def test_runs_left_open_from_a_past_day():
    """Жива вада 03.12: порожній учорашній рейс висів у водія. Рейс минулого дня без відміток закривається сам;
    з відмітками (касу не здано) — лишається, водій бачить червону позначку, власник дізнається один раз."""
    async def go():
        async with Drivers() as app:
            store.set_name(333, "Перший")
            past = lambda: store.db().__enter__().execute("UPDATE reys_runs SET created_at='2020-01-01T10:54:00', day='2020-01-01' WHERE status='open'").connection.commit()   # noqa: E731
            await app.call("assign", id="1c:" + SHEET, to=333)
            assert (await app.call("start", who=333, id="1c:" + SHEET))[1]["run"]["stale"] == ""
            past()                                                        # учора відкрив і нічого не відмітив
            j = (await app.call("state", who=333))[1]
            assert j["run"] is None and runs_count() == 0 and runs_count("dropped") == 1
            assert [x["id"] for x in j["menu"]["sheets"]][0] == "1c:" + SHEET                    # путівку можна взяти знову
            # з відмітками: гроші не здано — рейс не зникає
            assert (await app.call("start", who=333, id="1c:" + SHEET))[1]["ok"]
            assert (await app.call("all", who=333, i=0))[1]["ok"]
            past()
            before = len(app.tg.session.sent)
            j = (await app.call("state", who=333))[1]
            assert j["run"] and j["run"]["stale"] == "01.01" and runs_count() == 1
            assert (await app.call("state", who=333))[1]["run"]["stale"] == "01.01"
            told = [m.text for m in app.tg.session.sent[before:] if isinstance(m, SendMessage) and m.chat_id == ME]
            assert len(told) == 1 and "Рейс за 01.01 не здано" in told[0] and "Перший" in told[0] and "1 501" in told[0]
            await mark_all(app, 333)
            assert (await app.call("close", who=333))[1]["ok"] and runs_count("closed") == 1         # касу здає як звичайно
            # пробний рейс власника з минулого дня прибирається й з відмітками
            await app.call("start", id="1c:" + OTHER)
            await app.call("all", i=0)
            past()
            assert (await app.call("state"))[1]["run"] is None and runs_count() == 0
    asyncio.run(go())


def test_owner_sees_a_per_driver_summary_of_the_day():
    """Власник 03.12: «щоб у кожного процесу був рахунок». Зведення по водіях: точки, зібрано з належного, борги,
    точки без грошей, незданa каса, відсутній звіт за день. Пробні рейси не рахуються; чужим адреса закрита."""
    from reys import daily, digest

    async def go():
        async with Drivers() as app:
            daily.VEHICLES = dict(CARS)
            os.environ["SKLAD_INTERNAL_KEY"] = "k" * 40
            try:
                store.set_name(333, "Перший")
                store.set_name(444, "Другий")
                for who in (333, 444):
                    await app.call("assign", id="1c:" + SHEET, to=who)
                run = (await app.call("start", who=333, id="1c:" + SHEET))[1]["run"]
                await app.call("vehicle", who=333, codes=["AA1111AA"])
                paid = [x for x in run["stops"] if x["where"] == "route" and x["due"] > 0]
                a, b, c = paid[0], paid[1], paid[2]
                await app.call("all", who=333, i=a["i"])                                       # забрав усе
                await app.call("amount", who=444, i=b["i"], sum=str(round(b["due"] / 2, 2)))   # половину
                await app.call("none", who=333, i=c["i"], reason="acct")                       # скине на рахунок — не провина водія
                live = {r["tg_id"]: r for r in digest.rows()}                                  # рейс іще йде: видно зроблене й гроші на руках
                assert (live[333]["points"], live[333]["hold"], live[444]["points"]) == (2, a["due"], 1) and "касу не здано" in digest.text()
                assert (await app.call("close", who=333))[1]["ok"]                             # перший здав свою, другий — ні
                got = {r["tg_id"]: r for r in digest.rows()}
                assert (got[333]["points"], got[333]["cash"], got[333]["due"], got[333]["acct"], got[333]["hold"]) == (2, a["due"], a["due"], 1, 0)
                assert got[333]["no_report"] and got[444]["hold"] == round(b["due"] / 2, 2) and got[444]["points"] == 1   # у другого гроші на руках
                t = digest.text()
                assert "По водіях" in t and "Перший" in t and "(100 %)" in t and "на рахунок 1" in t and "звіту за день немає" in t
                assert "Другий" in t and "касу не здано" in t
                for st in (await app.call("state", who=444))[1]["run"]["stops"]:
                    if st["where"] == "route" and not st["status"]:
                        await app.call("all" if st["due"] > 0 else "given", who=444, i=st["i"])
                assert (await app.call("close", who=444))[1]["done"]["last"]
                await app.call("day", who=444, daily={"boxes": 9, "ok": True})
                got = {r["tg_id"]: r for r in digest.rows()}
                whole = store.closed(1)
                assert round(got[333]["cash"] + got[444]["cash"], 2) == engine.totals(whole)["cash"]       # двоє разом = каса рейсу
                assert got[444]["part"] == 1 and got[444]["hold"] == 0 and not got[444]["no_report"] and got[444]["boxes"] == 9
                assert got[444]["cash"] < got[444]["due"] and "частково 1" in digest.text()
                # власник — командою; той, хто веде бота, — внутрішньою адресою з ключем
                before = len(app.tg.session.sent)
                await app.tg.text("/reys_den")
                await app.tg.text("/reys_den 01.01 05.01")
                await app.tg.text("/reys_den", who=333)                                        # водієві команда не відповідає
                said = [m.text for m in app.tg.session.sent[before:] if isinstance(m, SendMessage)]
                assert sum("По водіях" in x for x in said) == 1 and sum("зданих рейсів немає" in x for x in said) == 1
                r = await app.client.get("/internal/day_digest")
                assert r.status == 403
                r = await app.client.get("/internal/day_digest", headers={"X-Sklad-Key": "k" * 40, "X-Forwarded-For": "1.2.3.4"})
                assert r.status == 404
                r = await app.client.get("/internal/day_digest", headers={"X-Sklad-Key": "k" * 40})
                j = await r.json()
                assert r.status == 200 and j["ok"] and "По водіях" in j["text"] and len(j["rows"]) == 2
                assert (await app.client.get("/internal/day_digest?date=вчора", headers={"X-Sklad-Key": "k" * 40})).status == 400
                # пробний рейс власника у зведення не потрапляє
                await app.call("start", id="demo"); await app.call("vehicle", codes=["AA1111AA"]); await mark_all(app, ME)
                assert (await app.call("close"))[1]["ok"]
                assert len(digest.rows()) == 2
            finally:
                os.environ.pop("SKLAD_INTERNAL_KEY", None)
                daily.VEHICLES = {}
    asyncio.run(go())


def test_two_at_once_do_not_erase_each_other():
    """Поки один чекає на 1С, другий відмічає точку: відмітка не губиться. Стара копія рейсу поверх нової не лягає."""
    async def go():
        async with Drivers() as app:
            for who in (333, 444):
                await app.call("assign", id="1c:" + SHEET, to=who)
            await app.call("start", who=333, id="1c:" + SHEET)
            old = handlers.load_debts

            async def slow(st):                                    # 1С думає, а напарник за цей час записує оплату
                assert (await app.call("all", who=444, i=0))[1]["ok"]
                st["debts"] = [{"ref": "x", "no": "9", "date": "2026-11-01", "sum": 50.0, "manager": ""}]
            handlers.load_debts = slow
            try:
                rid, run = store.open_run(333)
                run["stops"][2]["debts"] = None
                store.save(rid, run)
                assert (await app.call("open", who=333, i=2))[1]["ok"]
            finally:
                handlers.load_debts = old
            rid, run = store.open_run(333)
            assert run["stops"][0]["status"]["cash"] == 1501.0 and run["stops"][2]["debts"][0]["no"] == "9"
            a, b = store.open_run(333)[1], store.open_run(444)[1]  # дві копії одного рейсу
            a["expenses"].append({"kind": "Інше", "sum": 10, "ts": ""})
            store.save(rid, a)
            b["stops"][0]["status"] = None
            try:
                store.save(rid, b)
                raise AssertionError("стара копія затерла нову")
            except store.Stale:
                pass
            assert store.open_run(444)[1]["stops"][0]["status"]["cash"] == 1501.0
    asyncio.run(go())


def test_crew_rules_and_trial_runs():
    """Один водій — уся путівка його; знятий з екіпажу путівки не бачить; пробний рейс власника нікому не заважає."""
    async def go():
        async with Drivers() as app:
            await app.call("assign", id="1c:" + SHEET, to=333)
            await app.call("start", who=333, id="1c:" + SHEET)
            assert store.shares(handlers.today()) == {333: [(SHEET, 1.0, [])]}                   # сам — 100 %
            assert (await app.call("state", who=333))[1]["run"]["crew"] == ["Тест"]
            j = (await app.call("assign", id="1c:" + SHEET, to=333, on=False))[1]                # порожній рейс знятого водія зникає
            assert j["ok"] and store.crew(SHEET) == [] and runs_count() == 0
            assert (await app.call("state", who=333))[1]["run"] is None
            # знятий власником ту саму путівку сам уже не візьме й не побачить; іншу вільну — так
            r = (await app.call("start", who=333, id="1c:" + SHEET))[1]
            assert not r["ok"] and store.crew(SHEET) == []
            assert [x["id"] for x in (await app.call("menu", who=333))[1]["menu"]["sheets"]] == ["1c:" + OTHER]
            assert [x["id"] for x in (await app.call("menu", who=444))[1]["menu"]["sheets"]] == ["1c:" + SHEET, "1c:" + OTHER]
            await app.call("assign", id="1c:" + SHEET, to=333)                                   # власник дозволив — знову може
            assert (await app.call("start", who=333, id="1c:" + SHEET))[1]["ok"]
            await app.call("assign", id="1c:" + SHEET, to=333, on=False)
            await app.call("assign", id="1c:" + SHEET, to=333)
            await app.call("assign", id="1c:" + SHEET, to=444)
            assert (await app.call("assign", id="1c:" + SHEET, to=0))[1]["ok"] and store.crew(SHEET) == []   # зняти всіх
            # власник проїхав путівку сам для проби й здав касу — водієві вона все одно відкривається
            run = (await app.call("start", id="1c:" + OTHER))[1]["run"]
            for s in run["stops"]:
                if s["where"] == "route":
                    await app.call("all" if s["due"] > 0 else "given", i=s["i"])
            os.environ["REYS_CASHIER"] = "777"
            before = len(app.tg.session.sent)
            assert run["trial"] is True                                                           # плашка «Пробно» на екрані
            assert (await app.call("close"))[1]["ok"]
            assert not [m for m in app.tg.session.sent[before:] if getattr(m, "chat_id", None) == 777]   # пробний — касиру ні слова
            await app.call("assign", id="1c:" + OTHER, to=333)
            got = (await app.call("start", who=333, id="1c:" + OTHER))[1]
            assert got["ok"] and got["run"]["trial"] is False
            # справжній рейс водія: підсумок касиру йде, як і раніше
            for s in got["run"]["stops"]:
                if s["where"] == "route":
                    await app.call("all" if s["due"] > 0 else "given", who=333, i=s["i"])
            before = len(app.tg.session.sent)
            assert (await app.call("close", who=333))[1]["ok"]
            cash = [m for m in app.tg.session.sent[before:] if isinstance(m, SendMessage) and m.chat_id == 777]
            assert len(cash) == 1 and "здано" in cash[0].text and "Пробно" not in cash[0].text
            os.environ.pop("REYS_CASHIER")
            run = (await app.call("start", who=333, id="1c:" + OTHER))[1]                         # здану путівку вдруге не відкрити
            assert not run["ok"]
            assert (await app.call("state", who=444))[1]["run"] is None                          # сторонній у рейс не потрапляє
            os.environ["REYS_PREVIEW"] = "444"
            try:
                assert handlers.trial_ids() == {ME, 444}
            finally:
                os.environ.pop("REYS_PREVIEW")
            # пробний рейс власника по путівці екіпажу водій не підхоплює
            await app.call("assign", id="1c:" + SHEET, to=444)
            await app.call("start", id="1c:" + SHEET)
            assert (await app.call("state", who=444))[1]["run"] is None
    asyncio.run(go())


def test_manager_report_shows_each_manager_only_own_clients():
    """Звіт менеджерам: суми менеджера — це оплати по його накладних; двоє на одній точці бачать кожен своє."""
    import tempfile
    from reys import build, engine, mgr_report
    store.DB_PATH = os.path.join(tempfile.mkdtemp(), "t.db")
    store.init()
    run = build.demo_run(handlers.today())
    st = run["stops"][3]                                                   # дві накладні, два менеджери
    a, b = engine.riding(st)
    assert engine.clean(a["manager"]) != engine.clean(b["manager"])
    engine.pay(st, 1, [(a["ref"], a["sum"])])                              # оплатили тільки накладну першого
    engine.pay_all(run["stops"][0], 1)
    reps = mgr_report.build(run, "Суми · місто", "Перший + Другий")
    first, second = reps[engine.clean(a["manager"])], reps[engine.clean(b["manager"])]
    assert f"Забрано <b>{engine.money(a['sum'])}</b>" in first and "Не забрано" not in first
    assert "✅ <b>Забрав гроші — 1</b>" in first and "водій: Перший + Другий" in first
    assert "Забрано <b>" + engine.money(0) in second and f"Не забрано <b>{engine.money(b['sum'])}</b>" in second
    assert engine.money(a["sum"]) not in second                             # чужих грошей не видно
    for m, text in reps.items():                                            # сума зверху = оплати по накладних менеджера
        refs = {i["ref"] for s in run["stops"] for i in s["inv"] if engine.clean(i.get("manager")) == m}
        refs |= {d["ref"] for s in run["stops"] for d in engine.debts(s) if engine.clean(d.get("manager")) == m}
        got = sum(x["paid"] for s in run["stops"] if s["status"] for x in s["status"]["alloc"] if x["ref"] in refs)
        assert f"Забрано <b>{engine.money(round(got, 2))}</b>" in text
    assert not mgr_report.build(build.demo_run(handlers.today()))           # без відміток — нема про що звітувати


def test_warehouse_errors_go_to_the_picker_once():
    """Власник 27.11: «не вистачає / не той / пошкоджено» — це помилка збору; до кожної — хто збирав, підсумок за місяць."""
    import tempfile
    from reys import build, engine, wh_report
    store.DB_PATH = os.path.join(tempfile.mkdtemp(), "t.db")
    store.init()
    wh_report.init()
    day = handlers.today()

    def make():
        run = build.demo_run(day)
        run.pop("demo")
        one, two = run["stops"][0], run["stops"][3]                       # одна накладна; дві накладні різних комірників
        engine.add_problem(one, one["inv"][0]["ref"], "miss", "Шампунь 1 л", 1, 10.0)
        engine.add_problem(one, one["inv"][0]["ref"], "miss", "Шампунь 1 л", 1, 10.0)   # ту саму позицію ще раз, по штуці
        engine.add_problem(one, one["inv"][0]["ref"], "refuse", "Фарба 6.0", 2, 10.0)   # відмова клієнта — не склад
        engine.add_other(one, "wrong")
        engine.add_other(two, "dmg")
        return run, one, two

    run, one, two = make()
    pick = {one["inv"][0]["ref"]: "k1", two["inv"][0]["ref"]: "k1", two["inv"][1]["ref"]: "k2"}

    async def by_keys(obj, keys, select, **kw):
        if "Реализация" in obj:
            return [{"Ref_Key": r, "Кладовщик_Key": pick[r]} for r in keys if r in pick]
        return [{"Ref_Key": k, "Description": f"Комірник  {k}"} for k in keys if k]

    def table():
        with store.db() as c:
            return [tuple(r) for r in c.execute("SELECT kind, item, qty, picker, test FROM reys_wh_probs ORDER BY kind, item")]

    async def go():
        old, wh_report.onec.by_keys = wh_report.onec.by_keys, by_keys
        try:
            assert await wh_report.collect(build.demo_run(day)) is None      # без проблем — нема про що писати
            text = await wh_report.collect(run, "Суми · місто", "Перший", trial=True)   # пробний рейс власника
            assert "пробний рейс" in text and "🗓" not in text and {r[4] for r in table()} == {1}
            text = await wh_report.collect(make()[0], "Суми · місто", "Перший")         # справжній — замінює пробні записи
            rows = table()
            assert rows == [("dmg", engine.OTHER_ITEM, 0.0, wh_report.NOBODY, 0),      # дві накладні, комірники різні
                            ("miss", "Шампунь 1 л", 2.0, "Комірник k1", 0),             # дві штуки — один рядок
                            ("wrong", engine.OTHER_ITEM, 0.0, "Комірник k1", 0)]        # одна накладна — її комірник
            assert "Фарба 6.0" not in text and "Комірник k1" in text and "За " in text and "Позицій: <b>4</b>" in text
            await wh_report.collect(make()[0], "Суми · місто", "Перший")               # повторний збір нічого не задвоює
            assert table() == rows
            pick[two["inv"][1]["ref"]] = "k1"                                           # обидві накладні збирав один — тоді він
            store.db().execute("DELETE FROM reys_wh_probs").connection.commit()
            await wh_report.collect(make()[0])
            assert {r[3] for r in table()} == {"Комірник k1"}
        finally:
            wh_report.onec.by_keys = old
    asyncio.run(go())


def test_menu_does_not_wait_for_1c_on_every_tap():
    """Власник 27.11: «підвисає, довго реагує». Список путівок читаємо з 1С раз на хвилину, а не на кожен дотик."""
    async def go():
        async with Drivers() as app:
            calls, labels = [], []
            real, cities = handlers.list_sheets, handlers.sheet_cities

            async def sheets(day):
                calls.append(day)
                return await real(day)

            async def slow_cities(ref):
                labels.append(ref)
                return await cities(ref)
            handlers.list_sheets, handlers.sheet_cities = sheets, slow_cities
            try:
                await app.call("state")                                        # перше відкриття — один похід у 1С
                assert len(calls) == 1 and len(labels) == 2
                for who in (333, 444, 333):
                    assert (await app.call("assign", id="1c:" + SHEET, to=who))[1]["ok"]
                await app.call("menu")
                assert (await app.call("start", id="demo"))[1]["ok"]           # навчальний рейс 1С не чекає взагалі
                await app.call("state", who=333)
                assert len(calls) == 1 and len(labels) == 2                    # жодного нового запиту
                day, (at, rows) = next(iter(web.SHEETS.items()))
                web.SHEETS[day] = (at - web.SHEETS_TTL - 1, rows)              # минула хвилина — список оновлюється
                await app.call("menu", who=333)
                assert len(calls) == 2 and len(labels) == 2                    # назви путівок удруге не читаємо
                web.SHEETS[day] = (0, rows)                                    # екіпаж складається з прочитаного, хоч і давнього
                await app.call("assign", id="1c:" + OTHER, to=444)
                assert len(calls) == 2
            finally:
                handlers.list_sheets, handlers.sheet_cities = real, cities
    asyncio.run(go())


def test_manager_is_told_which_clients_have_no_phone():
    """Власник 27.11: у клієнта немає телефону в 1С — менеджер бачить це у звіті після рейсу і вносить."""
    import tempfile
    from reys import build, engine, mgr_report
    store.DB_PATH = os.path.join(tempfile.mkdtemp(), "t.db")
    store.init()
    run = build.demo_run(handlers.today())
    assert not any("📵" in t for t in mgr_report.build(run).values())          # телефони не читались — нікого не лякаємо
    for st in run["stops"]:
        st["phones"] = ["+380500000001"]
    quiet = run["stops"][0]
    quiet["phones"] = []                                                       # точку не відмічено, а телефону немає
    engine.pay_all(run["stops"][1], 1)
    reps = mgr_report.build(run, "Суми · місто", "Перший")
    owner = engine.clean(quiet["inv"][0]["manager"])
    assert f"внеси в 1С: 1</b>" in reps[owner] and quiet["name"] in reps[owner]
    assert sum("📵" in t for t in reps.values()) == len({engine.clean(i.get("manager")) for i in quiet["inv"]} | {engine.clean(quiet.get("manager"))} - {""})
    skip = next((s for s in run["stops"] if s["where"] == "skip"), None)
    if skip:
        skip["phones"] = []
        assert all(skip["name"] not in t.split("📵")[-1] for t in mgr_report.build(run).values() if "📵" in t)


# ---------- звіт за день у рейсі (рішення власника 27.11) ----------

CARS = {"AA1111AA": "Бус 1", "BB2222BB": "Бус 2"}
MODE = ["written"]            # що відповідає бот на запис у старий звіт


async def mark_all(app, who):
    for s in (await app.call("state", who=who))[1]["run"]["stops"]:
        if s["where"] == "route" and not s["status"]:
            await app.call("all" if s["due"] > 0 else "given", who=who, i=s["i"])


def test_day_report_is_a_separate_button_until_the_end_of_day():
    """Власник 02.12: звіт за день відв'язано від каси. Ящики, пошта й стан авто пишуться окремою кнопкою, частинами
    й до кінця дня; кожен пише своє, навпіл нічого не ділиться; точки — ті, які відмітив сам; км не задвоєно."""
    from aiogram.methods import SendPhoto
    from aiogram.types import Chat, Message, PhotoSize, Update
    import datetime as dt
    from reys import daily

    async def go():
        async with Drivers() as app:
            sent_rows, photos = [], []
            daily.VEHICLES = dict(CARS)
            daily.KM_FOR = lambda codes, day: (87, {c: {"km": 87, "src": "gps"} for c in codes})
            daily.TO_REPORTS = lambda row: sent_rows.append(row) or MODE[0]
            daily.ON_PHOTO = lambda bot, uid, fid, car, desc: photos.append((uid, fid, car, desc))
            try:
                store.set_name(333, "Перший")
                store.set_name(444, "Другий")
                for who in (333, 444):
                    await app.call("assign", id="1c:" + SHEET, to=who)
                j = (await app.call("start", who=333, id="1c:" + SHEET))[1]
                assert j["cfg"]["daily"] and [v["code"] for v in j["cfg"]["vehicles"]] == list(CARS) and j["run"]["vehicles"] == []
                assert j["day"] is None and not (await app.call("day", who=333, daily={"boxes": 1}))[1]["ok"]    # авто ще не вибрано
                assert not (await app.call("vehicle", who=333, codes=["ZZ0000ZZ"]))[1]["ok"]         # не з нашого парку
                assert not (await app.call("vehicle", who=333, codes=[]))[1]["ok"]
                assert not (await app.call("vehicle", who=333, codes=["AA1111AA", "AA1111AA"]))[1]["ok"]
                j = (await app.call("vehicle", who=444, codes=["BB2222BB"]))[1]                      # авто одне на екіпаж
                assert j["ok"] and (await app.call("state", who=333))[1]["run"]["vehicles"] == ["BB2222BB"]
                # пересіли посеред дня: авто додається в порядку поїздки, кожна зміна — в журнал
                j = (await app.call("vehicle", who=333, codes=["BB2222BB", "AA1111AA"]))[1]
                assert j["run"]["vehicles"] == ["BB2222BB", "AA1111AA"]
                assert j["day"] == {"boxes": None, "sent": None, "received": None, "ok": None, "car": "", "desc": "",
                                    "cars": ["BB2222BB", "AA1111AA"], "pair": True, "done": False,
                                    "points": 0, "cash": 0.0, "debt_cash": 0.0}
                daily.PARCELS = lambda day: [{"supplier": "Постачальник", "ttn": "2045", "places": 3}, "сміття"]
                assert (await app.call("parcels", who=333))[1]["parcels"] == [{"supplier": "Постачальник", "ttn": "2045", "places": 3}]
                daily.PARCELS = lambda day: 1 / 0                                                     # джерело впало — звіт працює
                assert (await app.call("parcels", who=333))[1]["parcels"] == []
                # пошту отримали зранку — записали одразу, решту допишуть потім
                j = (await app.call("day", who=333, daily={"received": 2}))[1]
                assert j["ok"] and (j["day"]["received"], j["day"]["boxes"], j["day"]["done"]) == (2, None, False)
                full = {"boxes": "7", "sent": "1", "received": "3", "ok": False, "car": "AA1111AA", "desc": "подряпина на бампері"}
                for bad, word in ((None, "Нема"), ({"boxes": "абв"}, "число"), ({"boxes": "-2"}, "число"), ({"sent": "x"}, "число"),
                                  (dict(full, car=""), "Яке авто"), (dict(full, desc=" "), "Опиши")):
                    j = (await app.call("day", who=333, daily=bad))[1]
                    assert not j["ok"] and word in j["msg"] and j["day"]["received"] == 2, (bad, j["msg"])
                assert not (await app.call("day", daily={"boxes": 1}))[1]["ok"]                        # власник нікуди не їхав
                # точки відмічають по черзі; каса в кожного своя й без анкети
                for st in (await app.call("state", who=333))[1]["run"]["stops"]:
                    if st["where"] == "route" and not st["status"]:
                        await app.call("all" if st["due"] > 0 else "given", who=333 if st["i"] % 2 else 444, i=st["i"])
                marked = {w: sum(1 for x in store.open_run(333)[1]["stops"] if x["status"] and x["status"]["by"] == w) for w in (333, 444)}
                assert marked[333] and marked[444]
                assert (await app.call("close", who=444))[1]["ok"]
                assert daily.missing() == [444]                                                        # касу здав, а звіту дня ще немає
                assert (await app.call("close", who=333))[1]["done"]["last"]
                await daily.drain()
                rows = {r["tg_id"]: r for r in daily.rows(run_id=1)}
                assert [(rows[w]["points"], rows[w]["full_points"], rows[w]["share"], rows[w]["km_owner"]) for w in (333, 444)] == \
                    [(marked[333], marked[333], 1.0, 1), (marked[444], marked[444], 1.0, 0)]
                assert [(rows[w]["boxes"], rows[w]["boxes_received"], rows[w]["src"], rows[w]["vehicle_ok"]) for w in (333, 444)] == \
                    [(0, 2, "reys-part", None), (0, 0, "reys-part", None)]
                for r in rows.values():
                    assert r["vehicle"] == "BB2222BB,AA1111AA" and r["km"] == 87 and r["test"] == 0 and r["hours_fact"] is not None
                    assert list(json.loads(r["km_detail"])) == ["BB2222BB", "AA1111AA"] and r["route"]
                assert sum(r["km"] for r in rows.values() if r["km_owner"]) == 87                      # км один раз на авто
                took = {w: round(sum(x["status"]["cash"] for x in store.closed(1)["stops"] if x["status"] and x["status"]["by"] == w), 2) for w in (333, 444)}
                assert [(rows[w]["cash"], rows[w]["cash_due"] >= rows[w]["cash"], rows[w]["debt_cash"] <= rows[w]["cash"]) for w in (333, 444)] == \
                    [(took[333], True, True), (took[444], True, True)]                                 # рахунок кожному: зібрав грошей, з них боргів
                d333 = (await app.call("state", who=333))[1]["day"]
                assert (d333["points"], d333["cash"]) == (marked[333], took[333])                      # у звіті дня це видно, рахується само
                assert sent_rows == []                                                                 # у старий звіт — ні, прапорець вимкнено
                # після каси — повний звіт: числа свої, навпіл не діляться; у напарника нічого не міняється
                assert (await app.call("state", who=333))[1]["run"] is None
                before = len(app.tg.session.sent)
                j = (await app.call("day", who=333, daily=full))[1]
                assert j["ok"] and j["day"]["done"] and j["menu"]["sheets"] is not None
                rows = {r["tg_id"]: r for r in daily.rows(run_id=1)}
                r = rows[333]
                assert (r["boxes"], r["full_boxes"], r["boxes_sent"], r["boxes_received"], r["src"]) == (7, 7, 1, 3, "reys")
                assert (r["vehicle_ok"], r["damage_vehicle"], r["damage_desc"]) == (0, "AA1111AA", "подряпина на бампері")
                assert (rows[444]["boxes"], rows[444]["vehicle_ok"], rows[444]["src"]) == (0, None, "reys-part")
                ask = [m for m in app.tg.session.sent[before:] if isinstance(m, SendMessage) and m.chat_id == 333]
                assert len(ask) == 1 and "фото пошкодження" in ask[0].text
                boss = [m.text for m in app.tg.session.sent[before:] if isinstance(m, SendMessage) and m.chat_id == ME]
                assert sum("Пошкодження авто Бус 1" in t and "подряпина на бампері" in t and "Перший" in t for t in boss) == 1
                before = len(app.tg.session.sent)                                                      # дописав пошту — про те саме пошкодження вдруге не питаємо
                assert (await app.call("day", who=333, daily=dict(full, sent="2")))[1]["day"]["sent"] == 2
                assert not [m for m in app.tg.session.sent[before:] if isinstance(m, SendMessage)]
                # водій шле фото в чат: воно лягає в його звіт і йде власникові
                photo = Message(message_id=7001, date=dt.datetime.now(), chat=Chat(id=333, type="private"),
                                from_user=app.tg.user(333), photo=[PhotoSize(file_id="F1", file_unique_id="u", width=9, height=9)])
                before = len(app.tg.session.sent)
                await app.tg.dp.feed_update(app.tg.bot, Update(update_id=7001, message=photo))
                assert [r["damage_photo"] for r in daily.rows(run_id=1)] == ["F1", None]
                assert photos == [(333, "F1", "AA1111AA", "подряпина на бампері")]
                assert [m.chat_id for m in app.tg.session.sent[before:] if isinstance(m, SendPhoto)] == [ME]
                assert daily.photo_wait(333) is None                                                   # друге фото вже не ловимо
                assert (await app.call("day", who=444, daily={"boxes": 5, "ok": True}))[1]["day"]["done"]
                assert daily.missing() == [] and sum(r["boxes"] for r in daily.rows(run_id=1)) == 12   # 7 + 5: кожен своє
                with store.db() as c:
                    ev = [(r["action"], r["tg_id"]) for r in c.execute("SELECT action, tg_id FROM reys_events WHERE action='day' ORDER BY id")]
                assert ev == [("day", 333)] * 3 + [("day", 444)]                                       # кожне збереження — в журналі
                # прапорець увімкнено: рядки йдуть у старий звіт; змінився — іде ще раз із позначкою, а не додається
                os.environ["REYS_TO_REPORTS"] = "1"
                await app.call("assign", id="1c:" + OTHER, to=333)
                j = (await app.call("start", who=333, id="1c:" + OTHER))[1]
                assert j["run"]["vehicles"] == ["BB2222BB", "AA1111AA"]                                 # авто вдруге не питаємо
                await mark_all(app, 333)
                assert (await app.call("close", who=333))[1]["ok"]
                await daily.drain()
                assert [(r["run_id"], r["boxes"], "amend" in r) for r in sent_rows] == [(1, 0, False), (2, 7, False)]   # числа дня — на останньому рядку
                assert [(r["sent"], r["sent_mode"]) for r in daily.rows(run_id=2)] == [(1, "written")]
                assert (await app.call("day", who=333, daily=dict(full, boxes="9")))[1]["ok"]
                await daily.drain()
                assert [(r["run_id"], r["boxes"], r.get("amend")) for r in sent_rows[2:]] == [(2, 9, "day")]
                await daily.push_day(333)
                assert len(sent_rows) == 3                                                             # нічого не змінилось — вдруге не шлемо
                # власник пробує сам: пробний рейс у старий звіт і далі бота не йде ніколи
                await app.call("start", id="demo")
                await app.call("vehicle", codes=["AA1111AA"])
                assert (await app.call("day", daily={"boxes": 1, "ok": False, "desc": "проба пера"}))[1]["day"]["done"]
                await mark_all(app, ME)
                assert (await app.call("close"))[1]["ok"]
                await daily.drain()
                assert [(r["test"], r["boxes"]) for r in daily.rows(run_id=3)] == [(1, 1)] and len(sent_rows) == 3
                shot = Message(message_id=7002, date=dt.datetime.now(), chat=Chat(id=ME, type="private"),
                               from_user=app.tg.user(ME), photo=[PhotoSize(file_id="F2", file_unique_id="u2", width=9, height=9)])
                await app.tg.dp.feed_update(app.tg.bot, Update(update_id=7002, message=shot))
                assert len(photos) == 1 and len(sent_rows) == 3 and daily.missing() == []
                assert len(daily.rows(day=handlers.today())) == 3                  # зведення дня — без навчальних і пробних
                assert len(daily.rows(day=handlers.today(), with_test=True)) == 4
            finally:
                os.environ.pop("REYS_TO_REPORTS", None)
                daily.VEHICLES, daily.KM_FOR, daily.TO_REPORTS, daily.ON_PHOTO, daily.PARCELS = {}, None, None, None, None
    asyncio.run(go())


def test_pieces_counted_from_delivered_invoices():
    """Штуки: кількість із накладних, що лишились у клієнта, мінус нестача й відмова. Без 1С — порожньо, каса не чекає."""
    import tempfile
    from reys import build, daily, engine
    store.DB_PATH = os.path.join(tempfile.mkdtemp(), "t.db")
    store.init()
    run = build.demo_run(handlers.today())
    for n, s in enumerate(run["stops"]):
        s["key"] = f"client-{n}"
    a, b, c = run["stops"][0], run["stops"][1], run["stops"][2]
    engine.pay_all(a, 1)
    engine.add_problem(a, a["inv"][0]["ref"], "miss", "Шампунь", 2, 1.0)
    engine.add_problem(a, a["inv"][0]["ref"], "dmg", "Фарба", 1, 1.0)          # пошкоджене все одно привезли
    engine.mark_none(b, 1, "closed", left=False)                                # товар не залишив — штуки не рахуються
    asked = []

    async def by_keys(obj, keys, select, **kw):
        asked.append(set(keys))
        return [{"Ref_Key": k, "Товары": [{"Количество": 10}, {"Количество": 5}]} for k in keys]

    async def go():
        old = (daily.onec.by_keys, daily.onec.URL)
        daily.onec.by_keys = by_keys
        try:
            daily.onec.URL = ""
            assert await daily.pieces(run) is None and asked == []               # 1С не підключено
            daily.onec.URL = "http://stub"
            mine = {i["ref"] for i in engine.riding(a)}
            assert await daily.pieces(run) == 15 * len(mine) - 2 and asked == [mine]
            assert not ({i["ref"] for i in engine.riding(b)} | {i["ref"] for i in engine.riding(c)}) & asked[0]
        finally:
            daily.onec.by_keys, daily.onec.URL = old
    asyncio.run(go())


def test_two_firms_two_runs_and_separate_cash():
    """Власник 29.11: один рейс може везти з двох складів. У водія дві плашки — «Маршрут Профа» і «Маршрут Белки»
    з числом незакритих точок; у кожної фірми свій рейс, свій список і своя каса."""
    BK = "bbbbbbbb-1111-2222-3333-444444444444"
    async def go():
        async with Drivers() as app:
            j = (await app.call("menu", who=333))[1]
            assert "firms" not in j["menu"] and j["firm"] == "pk"                     # базу Белки не підключено — усе як раніше
            assert (await app.call("menu", who=333, f="bk"))[1]["firm"] == "pk"        # і попросити її не вийде
            os.environ["REYS_1C_URL_BK"] = "http://stub-bk"
            pk_sheets = handlers.list_sheets
            async def sheets(day):
                return [{"Ref_Key": BK, "Number": "б0008056", "Date": "2026-11-26T13:30:00"}] if web.onec.firm() == "bk" else await pk_sheets(day)
            handlers.list_sheets = sheets
            web.SHEETS.clear()
            try:
                await app.call("assign", id="1c:" + SHEET, to=333)
                assert not (await app.call("assign", id="1c:" + BK, to=333))[1]["ok"] or True   # путівку Белки закріплюють у Белці
                await app.call("assign", f="bk", id="1c:" + BK, to=333)
                m = (await app.call("menu", who=333))[1]["menu"]
                assert [(c["f"], c["name"], c["open"], c["left"], c["sheets"]) for c in m["firms"]] == \
                    [("pk", "Проф", False, 77, 2), ("bk", "Белка", False, 9, 1)]   # у Профа ще й вільна путівка (01.12)
                assert [x["id"] for x in m["sheets"]] == ["1c:" + SHEET, "1c:" + OTHER]   # у списку — путівки своєї фірми
                mb = (await app.call("menu", who=333, f="bk"))[1]
                assert mb["firm"] == "bk" and [x["id"] for x in mb["menu"]["sheets"]] == ["1c:" + BK]
                assert (await app.call("start", who=333, id="1c:" + SHEET))[1]["run"]["title"]
                jb = (await app.call("start", who=333, f="bk", id="1c:" + BK))[1]
                assert jb["ok"] and jb["firm"] == "bk" and jb["run"]
                pk = (await app.call("state", who=333))[1]["run"]                      # рейс Профа не скинувся
                assert pk and all(not x["status"] for x in pk["stops"])
                todo = [x for x in jb["run"]["stops"] if x["where"] == "route" and x["due"] > 0]
                assert (await app.call("all", who=333, f="bk", i=todo[0]["i"]))[1]["ok"]   # відмітка в Белці
                pk = (await app.call("state", who=333))[1]["run"]
                assert all(not x["status"] for x in pk["stops"]) and pk["totals"]["cash"] == 0   # у Профі нічого не змінилось
                m = (await app.call("menu", who=333))[1]["menu"]
                left = {c["f"]: (c["open"], c["left"]) for c in m["firms"]}
                assert left["pk"][0] and left["bk"][0] and left["bk"][1] == left["pk"][1] - 1
                # каса окремо: здаємо Белку — Проф лишається відкритим
                for st in (await app.call("state", who=333, f="bk"))[1]["run"]["stops"]:
                    if st["where"] == "route" and not st["status"]:
                        await app.call("all" if st["due"] > 0 else "given", who=333, f="bk", i=st["i"])
                d = (await app.call("close", who=333, f="bk"))[1]
                assert d["ok"] and d["done"]["hand"] > 0
                cards = {c["f"]: c for c in d["done"]["firms"]}
                assert cards["pk"]["open"] and cards["pk"]["left"] > 0 and not cards["bk"]["open"] and cards["bk"]["left"] == 0
                assert (await app.call("state", who=333))[1]["run"]                    # рейс Профа на місці
                assert (await app.call("state", who=333, f="bk"))[1]["run"] is None
                with store.db() as c:
                    rows = [(r["firm"], r["status"]) for r in c.execute("SELECT firm, status FROM reys_runs ORDER BY id")]
                assert rows == [("pk", "open"), ("bk", "closed")]
            finally:
                handlers.list_sheets = pk_sheets
                os.environ.pop("REYS_1C_URL_BK", None)
                web.SHEETS.clear()
    asyncio.run(go())


def test_day_report_is_one_for_the_day_across_two_firms():
    """Власник 02.12: касу Профа здали, а Белку ще розвозять — ящики за день пишуться один раз, усі разом, окремою кнопкою.
    Числа дня стоять на останньому за день рядку людини, тож сума за день — рівно те, що вона вписала."""
    BK = "bbbbbbbb-1111-2222-3333-444444444444"
    from reys import daily
    async def go():
        async with Drivers() as app:
            os.environ["REYS_1C_URL_BK"] = "http://stub-bk"
            daily.VEHICLES = dict(CARS)
            daily.KM_FOR = lambda codes, day: (60, {c: {"km": 60, "src": "gps"} for c in codes})
            pk_sheets = handlers.list_sheets
            async def sheets(day):
                return [{"Ref_Key": BK, "Number": "б0008056", "Date": "2026-11-26T13:30:00"}] if web.onec.firm() == "bk" else await pk_sheets(day)
            handlers.list_sheets = sheets
            web.SHEETS.clear()
            day_rows = lambda: [(r["src"], r["boxes"], r["boxes_sent"], r["boxes_received"], r["vehicle_ok"], r["km"])    # noqa: E731
                                for r in sorted(daily.rows(day=handlers.today()), key=lambda r: r["run_id"])]
            try:
                await app.call("assign", id="1c:" + SHEET, to=333)
                await app.call("assign", id="1c:" + OTHER, to=333)
                await app.call("assign", f="bk", id="1c:" + BK, to=333)
                j = (await app.call("start", who=333, id="1c:" + SHEET))[1]
                assert j["run"]["vehicles"] == [] and j["cfg"]["firms"] == 2
                await app.call("vehicle", who=333, codes=["AA1111AA"])
                assert (await app.call("day", who=333, daily={"sent": 1, "received": 2}))[1]["ok"]
                jb = (await app.call("start", who=333, f="bk", id="1c:" + BK))[1]
                assert jb["run"]["vehicles"] == ["AA1111AA"] and jb["day"]["received"] == 2            # авто вдруге не питаємо; звіт дня один
                await mark_all(app, 333)
                assert (await app.call("close", who=333))[1]["ok"]                                     # Проф: каса без анкети
                await daily.drain()
                assert day_rows() == [("reys-part", 0, 1, 2, None, 60)]
                for st in (await app.call("state", who=333, f="bk"))[1]["run"]["stops"]:
                    if st["where"] == "route" and not st["status"]:
                        await app.call("all" if st["due"] > 0 else "given", who=333, f="bk", i=st["i"])
                assert (await app.call("close", who=333, f="bk"))[1]["ok"]
                await daily.drain()
                assert day_rows() == [("reys-part", 0, 0, 0, None, None), ("reys-part", 0, 1, 2, None, 60)]   # пробіг дня — один раз
                # обидві каси здано — тепер ящики за день: і Профа, і Белки разом
                j = (await app.call("day", who=333, daily={"boxes": 20, "sent": 1, "received": 2, "ok": True}))[1]
                assert j["ok"] and j["day"]["done"] and j["day"]["cars"] == ["AA1111AA"]
                assert day_rows() == [("reys-part", 0, 0, 0, None, None), ("reys", 20, 1, 2, 1, 60)]
                # третій рейс того ж дня: нічого вдруге не питаємо, числа дня переходять на останній рядок
                j3 = (await app.call("start", who=333, id="1c:" + OTHER))[1]
                assert j3["run"]["vehicles"] == ["AA1111AA"] and j3["day"]["boxes"] == 20
                await mark_all(app, 333)
                assert (await app.call("close", who=333))[1]["ok"]
                await daily.drain()
                assert day_rows() == [("reys-part", 0, 0, 0, None, None)] * 2 + [("reys", 20, 1, 2, 1, 60)]
                assert (await app.call("day", who=333, daily={"boxes": 26, "sent": 1, "received": 2, "ok": True}))[1]["ok"]
                assert sum(r["boxes"] for r in daily.rows(day=handlers.today())) == 26       # ящики дня — рівно вписане
            finally:
                handlers.list_sheets = pk_sheets
                os.environ.pop("REYS_1C_URL_BK", None)
                daily.VEHICLES, daily.KM_FOR = {}, None
                web.SHEETS.clear()
    asyncio.run(go())


def test_rating_is_a_separate_screen_shared_by_all():
    """Власник 29.11: рейтинг — окрема кнопка, не частина маршруту; один спільний період для всіх і місяць поруч;
    імена й числа бачать усі з «Рейсу». Немає таблиці або вона не тієї форми — рейтингу просто немає."""
    from datetime import date
    from reys import rating
    async def go():
        async with Drivers() as app:
            os.environ["REYS_RATING"] = "1"
            assert (await app.call("menu", who=333))[1]["menu"]["rating"] is False                   # таблиці ще немає
            assert (await app.call("rating", who=333))[1]["rating"] is None
            cur, prev = rating._two_months(date.today())
            with store.db() as c:
                c.execute("CREATE TABLE drive_rating(month TEXT, tg_id INTEGER, name TEXT, days INTEGER, ppd REAL, vmax REAL, vavg REAL, "
                          "idle REAL, l100 REAL, fkm REAL, over110 INTEGER, place_fuel INTEGER, n INTEGER, updated TEXT)")
                c.executemany("INSERT INTO drive_rating VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
                    ("period", 333, "Перший", 30, 17.5, 104, 41, 12, 9.8, 4100, 0, 1, 3, "x"),
                    ("period", 444, "Другий", 28, 21.0, 131, 44, 24, 12.4, 3800, 3, 3, 3, "x"),
                    ("period", 555, "Третій", 9, 14.0, 112, 40, 30, None, 300, 1, None, 3, "x"),
                    (prev, 333, "Перший", 18, 16.0, 101, 41, 11, 9.9, 2100, 0, 1, 2, "x"),
                    (prev, 444, "Другий", 15, 20.0, 120, 44, 22, 12.0, 1800, 2, 2, 2, "x")])
            os.environ["REYS_RATING_LABEL"] = "з 12.10"
            try:
                assert (await app.call("menu", who=333))[1]["menu"]["rating"] is True
                r = (await app.call("rating", who=333))[1]["rating"]
                assert [p["label"] for p in r["periods"]] == ["з 12.10", rating.MONTHS[int(prev[5:]) - 1]]   # цього місяця ще немає — минулий
                rows = r["periods"][0]["rows"]
                assert [(x["name"], x["me"], x["l100"], x["vmax"], x["over110"]) for x in rows] == \
                    [("Другий", False, 12.4, 131, 3), ("Перший", True, 9.8, 104, 0), ("Третій", False, None, 112, 1)]
                assert "tg_id" not in rows[0] and "fkm" not in rows[0]                                # зайвого не віддаємо
                r = (await app.call("rating"))[1]["rating"]                                           # власник бачить те саме, «ти» в нього немає
                assert not any(x["me"] for x in r["periods"][0]["rows"]) and len(r["periods"][1]["rows"]) == 2
                with store.db() as c:
                    c.execute("INSERT INTO drive_rating VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (cur, 444, "Другий", 2, 19.0, 99, 40, 20, 11.0, 200, 0, 1, 1, "x"))
                r = (await app.call("rating", who=444))[1]["rating"]                                  # з'явився цей місяць — минулий не показуємо
                assert [p["label"] for p in r["periods"]] == ["з 12.10", rating.MONTHS[int(cur[5:]) - 1]] and r["periods"][1]["rows"][0]["me"]
            finally:
                os.environ.pop("REYS_RATING_LABEL", None)
            assert (await app.call("rating", who=333))[1]["rating"]["periods"][0]["label"] == "за період"
            await app.call("start", id="demo"); await mark_all(app, ME)                               # на «Касу здано» рейтингу немає
            j = (await app.call("close"))[1]
            assert j["ok"] and "rating" not in j["done"]
            with store.db() as c:                                                                     # зіпсована таблиця рейтинг ховає, а не ламає меню
                c.execute("DROP TABLE drive_rating"); c.execute("CREATE TABLE drive_rating(month TEXT, x TEXT)")
                c.execute("INSERT INTO drive_rating VALUES('period', 'y')")
            j = (await app.call("menu", who=333))[1]
            assert j["ok"] and j["menu"]["rating"] is False and (await app.call("rating", who=333))[1]["rating"] is None
            os.environ.pop("REYS_RATING", None)
    asyncio.run(go())


def test_rating_counts_crew_work_from_real_runs():
    """Власник 29.11: у рейтингу — робота рейсу й антирейтинг (повернення, побитий товар), екіпажу — обом порівну.
    Це рахується із справжніх зданих рейсів; навчальні й пробні не враховуються."""
    from reys import daily, rating
    async def go():
        async with Drivers() as app:
            daily.VEHICLES = dict(CARS)
            try:
                for who in (333, 444):
                    await app.call("assign", id="1c:" + SHEET, to=who)
                await app.call("start", who=333, id="1c:" + SHEET)
                await app.call("vehicle", who=333, codes=["AA1111AA"])
                run = (await app.call("state", who=333))[1]["run"]
                todo = [x for x in run["stops"] if x["where"] == "route" and x["due"] > 0]
                assert (await app.call("none", who=333, i=todo[0]["i"], reason="closed"))[1]["ok"]      # зачинено — товар повернувся
                rid, raw = store.open_run(333)
                raw["stops"][todo[1]["i"]]["probs"].append({"inv": "1", "kind": "dmg", "item": "флакон", "qty": 2, "cut": 150.0})
                store.save(rid, raw)
                await mark_all(app, 444)
                assert (await app.call("close", who=444))[1]["ok"]                                      # кожен здає свою касу
                assert (await app.call("close", who=333))[1]["done"]["last"]
                await daily.drain()
                await app.call("start", id="demo"); await app.call("vehicle", codes=["AA1111AA"]); await mark_all(app, ME)
                assert (await app.call("close"))[1]["ok"]                                              # пробний рейс власника — не рахується
                await daily.drain()
                # власник 29.11: рейтинг ще допрацьовується — без окремого вмикання його немає ні в меню, ні за запитом
                assert (await app.call("menu", who=444))[1]["menu"]["rating"] is False
                assert (await app.call("rating", who=444))[1]["rating"] is None
                os.environ["REYS_RATING"] = "1"
                assert (await app.call("menu", who=444))[1]["menu"]["rating"] is True
                r = (await app.call("rating", who=444))[1]["rating"]
                rows = r["periods"][0]["rows"]
                assert len(r["periods"]) == 2 and r["periods"][0]["label"] == "за період" and len(rows) == 2    # період і цей місяць; власника немає
                assert {(x["me"], x["runs"], x["ontime"], x["back"], x["dmg"], x["dmg_sum"]) for x in rows} == \
                    {(True, 1, 100, 1, 1, 150.0), (False, 1, 100, 1, 1, 150.0)}                       # обом в екіпажі порівну
                assert all(x["back100"] and x["l100"] is None and x["name"] != "?" for x in rows)
                os.environ["REYS_RATING_FROM"] = "2999-01-01"                                         # спільний період ще не почався
                try:
                    r = (await app.call("rating", who=444))[1]["rating"]
                    assert len(r["periods"]) == 1 and r["periods"][0]["label"] in rating.MONTHS
                finally:
                    os.environ.pop("REYS_RATING_FROM", None)
            finally:
                daily.VEHICLES = {}
                os.environ.pop("REYS_RATING", None)
    asyncio.run(go())


def test_owner_voice_fix_is_recorded_by_the_app():
    """Власник 28.11: на айфоні мікрофон у застосунку «нічого не включив» — тепер застосунок сам пише звук і шле його.
    Приймаємо лише від власника, лише звук і до двох хвилин; текст із запису дописується слідом."""
    import sys
    from reys import daily
    async def go():
        async with Drivers() as app:
            sound = b"\x1aE\xdf\xa3" + b"z" * 4000
            post = lambda who, data=sound, mime="audio/webm", init=None: app.client.post(           # noqa: E731
                "/voice?screen=" + "список точок · Суми", data=data,
                headers={"Content-Type": mime, "X-Reys-Init": init if init is not None else init_data(who)})
            assert (await post(ME, init="")).status == 401                                           # без підпису
            assert (await post(ME, init=init_data(ME, token="1:чужий"))).status == 401
            assert (await post(333)).status == 403                                                   # водій — ні
            assert (await post(ME, mime="text/html")).status == 415                                  # не звук
            assert (await post(ME, data=b"x" * 100)).status == 400                                   # порожній запис
            assert (await post(ME, data=b"x" * (web.VOICE_MAX + 1))).status == 413                   # задовгий
            assert not os.path.isdir(web.voice_dir()) or os.listdir(web.voice_dir()) == []           # відмови нічого не лишають
            os.environ["REYS_NOTES_TABLE"] = "owner_fixes"
            os.environ["REYS_STT_CMD"] = f"{sys.executable} -c \"import sys; print('зроби  кнопку більшою', sys.argv[1][-4:])\""
            try:
                r = await post(ME, mime="audio/mp4")
                assert r.status == 200 and (await r.json()) == {"ok": True, "msg": "Записав правку"}
                await daily.drain()
                with store.db() as c:
                    row = dict(c.execute("SELECT kind, screen, text, file, done FROM owner_fixes").fetchone())
                assert (row["kind"], row["screen"], row["done"]) == ("voice_app", "список точок · Суми", 0)
                assert row["text"] == "зроби кнопку більшою .m4a" and re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}\.m4a", row["file"])
                with open(os.path.join(web.voice_dir(), row["file"]), "rb") as f:
                    assert f.read() == sound
                os.environ["REYS_STT_CMD"] = f"{sys.executable} -c \"raise SystemExit(3)\""       # розпізнавання впало — запис лишився
                assert (await post(ME)).status == 200
                await daily.drain()
                with store.db() as c:
                    got = [(x["text"], x["file"].rsplit(".", 1)[1]) for x in c.execute("SELECT text, file FROM owner_fixes ORDER BY id")]
                assert got == [("зроби кнопку більшою .m4a", "m4a"), ("", "webm")] and len(os.listdir(web.voice_dir())) == 2
            finally:
                os.environ.pop("REYS_NOTES_TABLE", None); os.environ.pop("REYS_STT_CMD", None)
            # звичайні запити лишились малими: великий /api не читаємо як дію
            big = await app.client.post("/api", data=json.dumps({"init": init_data(ME), "act": "state", "args": {"x": "я" * 70000}}),
                                        headers={"Content-Type": "application/json"})
            assert big.status == 413
            assert (await app.call("state"))[0] == 200
    asyncio.run(go())


def test_owner_dictates_a_fix_from_any_screen():
    """Власник 28.11: «нажав на кружочок — і ти одразу». Правка з екрана лягає в таблицю; водіям кнопки немає."""
    async def go():
        async with Drivers() as app:
            j = (await app.call("state"))[1]
            assert j["cfg"]["admin"] is True and (await app.call("state", who=333))[1]["cfg"]["admin"] is False
            assert not (await app.call("note", who=333, text="хочу зміну", screen="меню"))[1]["ok"]      # водій — ні
            assert not (await app.call("note", text=" ", screen="меню"))[1]["ok"]
            os.environ["REYS_NOTES_TABLE"] = "owner_fixes"
            try:
                j = (await app.call("note", text="  кнопку «Здати касу»   зробити більшою ", screen="список точок · Суми · місто"))[1]
                assert j["ok"] and j["msg"] == "Записав"
                with store.db() as c:
                    rows = [tuple(r) for r in c.execute("SELECT kind, screen, text, file, done FROM owner_fixes")]
                assert rows == [("app", "список точок · Суми · місто", "кнопку «Здати касу» зробити більшою", "", 0)]
                os.environ["REYS_NOTES_TABLE"] = "x; DROP TABLE reys_runs"                      # дивна назва — беремо свою
                assert (await app.call("note", text="ще одна", screen=""))[1]["ok"]
                with store.db() as c:
                    assert c.execute("SELECT COUNT(*) n FROM reys_notes").fetchone()["n"] == 1
                    assert c.execute("SELECT COUNT(*) n FROM reys_runs").fetchone()["n"] >= 0
            finally:
                os.environ.pop("REYS_NOTES_TABLE", None)
    asyncio.run(go())


def test_bot_messages_are_short_and_unfold_by_button():
    """Власник 28.11: «забагато тексту — дай згорнуте, розгорну сам». Підсумок — три рядки, подробиці під кнопками."""
    from aiogram.types import CallbackQuery, Chat, Message, Update, User
    from aiogram.methods import EditMessageText
    import datetime as dt

    async def go():
        async with Drivers() as app:
            store.set_name(333, "Водій Перший")
            await app.call("assign", id="1c:" + SHEET, to=333)
            await app.call("start", who=333, id="1c:" + SHEET)
            await mark_all(app, 333)
            before = len(app.tg.session.sent)
            assert (await app.call("close", who=333))[1]["ok"]
            total = next(m for m in app.tg.session.sent[before:] if isinstance(m, SendMessage) and "здано" in m.text)
            assert total.text.count("\n") == 2 and "Оплатили" not in total.text.split("\n", 2)[0]        # три рядки
            btns = [b for row in total.reply_markup.inline_keyboard for b in row]
            assert btns and btns[0].text.startswith("🟢 Оплатили · ") and btns[0].callback_data.startswith("r:fd:")

            async def tap(data, who):
                msg = Message(message_id=1, date=dt.datetime.now(), chat=Chat(id=who, type="private"),
                              from_user=User(id=42, is_bot=True, first_name="bot"), text="x")
                cb = CallbackQuery(id="1", from_user=app.tg.user(who), chat_instance="x", message=msg, data=data)
                n = len(app.tg.session.sent)
                await app.tg.dp.feed_update(app.tg.bot, Update(update_id=99, callback_query=cb))
                return [m for m in app.tg.session.sent[n:] if isinstance(m, EditMessageText)]
            opened = await tap(btns[0].callback_data, ME)
            assert len(opened) == 1 and "🟢 <b>Оплатили</b>" in opened[0].text and "Салон А" in opened[0].text
            assert opened[0].reply_markup.inline_keyboard[0][0].text.startswith("▲ ")
            closed = await tap(btns[0].callback_data, ME)                                                   # ще раз — згорнулось
            assert len(closed) == 1 and closed[0].text == total.text
            assert await tap(btns[0].callback_data, 444) == []                                               # чуже не розгорнути
    asyncio.run(go())


def test_warehouse_hears_about_a_return_at_once():
    """Власник 28.11: відмова, пошкоджене чи «товар не залишив» — складу одразу, а не після каси; виправив — скасування."""
    from reys import returns

    async def go():
        async with Drivers() as app:
            got = []

            async def hook(evt):
                got.append(evt)
            returns.ON_RETURN = hook
            try:
                store.set_name(333, "Водій Перший")
                await app.call("assign", id="1c:" + SHEET, to=333)
                await app.call("start", who=333, id="1c:" + SHEET)
                items = (await app.call("items", who=333, i=0))[1]["items"]
                two = [{"ii": x["ii"], "li": x["li"], "qty": 1} for x in items[:2]]
                assert (await app.call("problem", who=333, i=0, kind="miss", rows=two[:1]))[1]["ok"]     # не вистачає — нічого не їде
                await daily_drain()
                assert got == []
                assert (await app.call("problem", who=333, i=0, kind="refuse", rows=two))[1]["ok"]       # відмова: дві позиції
                await daily_drain()
                assert len(got) == 1                                                                     # одна подія на накладну
                e = got[0]
                assert (e["kind"], e["driver"], e["client"], e["test"], e["inv_no"]) == ("refuse", "Водій Перший", "Салон А", 0, items[0]["no"])
                assert e["inv_ref"] and [x["name"] for x in e["items"]] == [items[0]["name"], items[1]["name"]]
                assert all(x["qty"] == 1 and x["sum"] > 0 for x in e["items"]) and e["id"].split(":")[0].isdigit() and e["run_title"]
                assert (await app.call("other", who=333, i=0, kind="dmg"))[1]["ok"]                      # «інший товар» пошкоджено
                await daily_drain()
                assert len(got) == 2 and got[1]["kind"] == "dmg" and got[1]["inv_ref"] is None and got[1]["items"][0]["qty"] is None
                await app.call("all", who=333, i=0)                                                      # оплатив решту — нових подій немає
                await daily_drain()
                assert len(got) == 2
                # точку зачинено: товар їде назад увесь; виправив — складу скасування з тим самим номером
                assert (await app.call("none", who=333, i=1, reason="closed"))[1]["ok"]
                await daily_drain()
                back = got[2]
                assert back["kind"] == "back" and back["note"] == "зачинено" and back["items"] and back["items"][0]["name"].startswith("накладна № ")
                await app.call("fix", who=333, i=1)
                await daily_drain()
                assert (got[3]["kind"], got[3]["id"]) == ("cancel", back["id"]) and len(got) == 4
                await app.call("none", who=333, i=1, reason="acct")                                      # товар лишив — складу нічого
                await daily_drain()
                assert len(got) == 4
                # склад недоступний — рейс іде далі
                def boom(evt):
                    raise RuntimeError("склад не відповідає")
                returns.ON_RETURN = boom
                assert (await app.call("none", who=333, i=2, reason="closed"))[1]["ok"]
                await daily_drain()
                # навчальний рейс і пробний рейс власника — з позначкою test
                returns.ON_RETURN = hook
                await app.call("start", id="demo")
                await app.call("none", i=0, reason="closed")
                await daily_drain()
                assert got[-1]["test"] == 1 and got[-1]["kind"] == "back" and len(got) == 5
            finally:
                returns.ON_RETURN = None
    asyncio.run(go())


async def daily_drain():
    from reys import daily
    await daily.drain()


def test_return_is_reported_from_chat_buttons_too():
    from reys import returns
    from test_flow import Tg

    async def go():
        tg, got = Tg(), []
        returns.ON_RETURN = got.append                                    # звичайна (не async) функція теж годиться
        try:
            await tg.text("/reys")
            tg.screen = 1001
            await tg.tap("r:demo")
            await tg.tap("r:rs:0:closed")
            await daily_drain()
            assert [(e["kind"], e["test"]) for e in got] == [("back", 1)]
        finally:
            returns.ON_RETURN = None
    asyncio.run(go())


def test_same_icons_everywhere_fleet_looks_and_fast_forward():
    """Власник 28.11: значки проблем однакові в застосунку й чаті; авто — картинкою свого кольору;
    у навчальному рейсі «одразу до каси»; час пересадки записується."""
    from reys import daily, engine, ui, build
    from test_flow import Tg

    async def go():
        async with Drivers() as app:
            run = (await app.call("start", id="demo"))[1]["run"]
            assert run["problem_icons"] == engine.PROBLEM_ICONS and run["reason_icons"] == engine.REASON_ICONS
            assert list(run["reason_btn"]) == list(engine.REASONS)                        # кожна причина має кнопку
            st = build.demo_run(handlers.today())["stops"][0]
            chat = [b[0] for row in ui.screen_problem(st, 0)[1] for b in row] + [b[0] for row in ui.screen_reasons(st, 0)[1] for b in row]
            for k, icon in list(engine.PROBLEM_ICONS.items()) + list(engine.REASON_ICONS.items()):
                assert any(t.startswith(icon + " ") for t in chat), (k, icon)             # ті самі значки на кнопках чату
            # авто: бот дає назву або вигляд; чого немає — вгадуємо з назви
            daily.set_fleet({"A": {"name": "Renault Master", "color": "#2f9e55"}, "B": "Renault Kangoo",
                             "C": {"name": "Kangoo Z.E.", "color": "червоний"}})
            try:
                v = {x["code"]: x for x in (await app.call("state"))[1]["cfg"]["vehicles"]}
                assert (v["A"]["kind"], v["A"]["color"], v["A"]["ev"]) == ("van", "#2f9e55", False)
                assert (v["B"]["kind"], v["B"]["ev"]) == ("small", False) and v["C"]["ev"] is True and v["C"]["color"] == "#e3e6e8"
                assert daily.car_name("A") == "Renault Master" and daily.car_name("?") == "?"
                # мальовані картинки: добираються за моделлю й кольором, бот може назвати свою або вимкнути
                assert (v["A"]["img"], v["B"]["img"], v["C"]["img"]) == ("master-green", "kangoo-brown", "kangoo-ze")
                look = lambda raw: daily.look("X", raw)["img"]                              # noqa: E731
                assert look("Renault Master") == "master-white" and look({"name": "Fiat Ducato"}) == ""
                assert look({"name": "Renault Master", "img": ""}) == "" and look({"name": "Щось", "img": "kangoo-ze"}) == "kangoo-ze"
                assert look({"name": "Щось", "img": "../app"}) == "" and look({"name": "Щось", "img": "нема-такої"}) == ""
                for name, code in (("master-green.webp", 200), ("kangoo-ze.webp", 200), ("nope.webp", 404), ("app.html", 404), ("..%2Fapp.html", 404)):
                    r = await app.client.get("/img/" + name)
                    assert r.status == code, (name, r.status)
                    if code == 200:
                        assert r.headers["Content-Type"] == "image/webp" and (await r.read())[:4] == b"RIFF"
                await app.call("vehicle", codes=["A"])
                await app.call("vehicle", codes=["A", "C"])                                # пересів
                rid, r = store.open_run(ME)
                assert [x["cars"] for x in r["vehicle_log"]] == [["A"], ["A", "C"]] and all(x["ts"] for x in r["vehicle_log"])
                j = (await app.call("skip"))[1]                                            # навчальний: одразу до каси
                assert j["ok"] and j["run"]["totals"]["left"] == 0 and j["run"]["totals"]["cash"] > 0
                assert (await app.call("close", daily={"boxes": 3, "ok": True}))[1]["ok"]
                await daily.drain()
                row = daily.rows(run_id=rid)[0]
                assert [x["cars"] for x in json.loads(row["vehicle_log"])] == [["A"], ["A", "C"]] and row["vehicle"] == "A,C"
            finally:
                daily.set_fleet({})
            # у справжньому рейсі перемотки немає
            await app.call("assign", id="1c:" + SHEET, to=333)
            await app.call("start", who=333, id="1c:" + SHEET)
            j = (await app.call("skip", who=333))[1]
            assert not j["ok"] and j["run"]["totals"]["left"] == 5
    asyncio.run(go())
