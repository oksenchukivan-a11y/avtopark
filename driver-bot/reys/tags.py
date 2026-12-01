"""Розбір коментаря менеджера із заявки: мітки для водія і день доставки."""
import os
import re
from datetime import date, timedelta

_L = r"[а-яіїєґёa-z]"
_RX = {
    "SV": re.compile(rf"(?<!{_L})св(?!{_L})|самовив|самовыв"),
    "BO": re.compile(r"без\s*оплат|(?<![а-яіїєґё])б\s*[/\\]\s*[о0o](?![а-яіїєґё])"),
    "NP": re.compile(rf"(?<!{_L})нп(?!{_L})|нов\w+\s+по[чш]т|поштомат|укрпо[чш]т"),
    "CALL": re.compile(r"набрат|зателеф|подзвон|позвон"),
    "DEBT": re.compile(r"забр\w*\.?\s*(борг|грош|деньг|долг)"),
    "RET": re.compile(r"поверненн|возврат|забр\w*\.?\s*возвр"),
}
_WD = [r"понеділ\w*|понедельн\w*", r"вівтор\w*|вторн\w*", r"серед[уаи]|сред[уаы]",
       r"четвер\w*|четверг\w*", r"п.?ятниц\w*", r"субот\w*|суббот\w*"]
_WD_RX = [re.compile(rf"(?<!{_L})(?:{p})") for p in _WD]
_DATE_RX = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?(?!\d)")

LABELS = {"SV": "самовивіз", "BO": "без оплати", "NP": "Нова пошта", "CALL": "набрати",
          "DEBT": "забрати борг", "RET": "забрати повернення", "DATE": "доставка пізніше"}


# Дні без рейсів, крім суботи й неділі (власник 01.12: свята, склади зачинені). Проміжок — через «..».
# Наступні свята додаються без коду: змінна REYS_NO_RIDE у тому самому вигляді, дати складаються з цими.
NO_RIDE_DAYS = "2026-12-31..2027-01-03"


def _days(spec: str) -> set:
    out = set()
    for part in (spec or "").replace(";", ",").split(","):
        a, _, b = part.strip().partition("..")
        try:
            first = date.fromisoformat(a.strip())
            last = date.fromisoformat(b.strip()) if b.strip() else first
        except ValueError:
            continue                                     # описку в налаштуванні пропускаємо, решта дат діє
        while first <= last and len(out) < 400:
            out.add(first)
            first += timedelta(days=1)
    return out


def no_ride(d: date) -> bool:
    """Цього дня рейсів немає: субота, неділя або свято зі списку."""
    return d.weekday() >= 5 or d in _days(NO_RIDE_DAYS) or d in _days(os.environ.get("REYS_NO_RIDE", ""))


def _off_holiday(d: date) -> date:
    """Менеджер назвав день, який випав на свято («на четвер», а це 31.12) — привезуть у перший день після свят.
    Суботу й неділю не чіпаємо: їх менеджер називає свідомо, і це вирішує людина."""
    holiday = _days(NO_RIDE_DAYS) | _days(os.environ.get("REYS_NO_RIDE", ""))
    return next_ride_day(d) if d in holiday else d


def next_ride_day(d: date) -> date:
    """Найближчий день після d, коли возять."""
    d += timedelta(days=1)
    while no_ride(d):
        d += timedelta(days=1)
    return d


_SV_OFF = re.compile(r"з\s+св\s+на\s+доставк")      # «з св на доставку» — передумали, везти


def tags_of(comment: str) -> set:
    t = (comment or "").lower()
    out = {k for k, rx in _RX.items() if rx.search(t)}
    if "SV" in out and _SV_OFF.search(t):
        out.discard("SV")
    return out


CHECK_TEXT = {"sv_date": "перевір: св + дата", "sv_deliver": "перевір: св + везти"}
_DELIVER = re.compile(rf"(?<!{_L})(?:за|до|від)?вез|доставк|достави")      # «везти на адресу», «завезти», «на доставку»


def check_of(comment: str, ordered: date) -> str:
    """Коментар, який програма не береться тлумачити сама (живий рейс 30.11). «св» у менеджерів — полиця самовивозу
    на складі; «покласти св» — відкласти туди. Здебільшого клієнт забирає сам, але буває «покласти св, на понеділок»
    чи «покласти св, везти на адресу» (перевірено по заявках листопада в 1С). Тож коли поруч зі «св» стоїть день доставки
    ('sv_date') або слово про доставку ('sv_deliver') — забере клієнт чи везти, вирішує начальник складу.
    Порожньо — усе однозначно."""
    t = (comment or "").lower()
    if "SV" not in tags_of(t):
        return ""
    if delivery_date(t, ordered) is not None:
        return "sv_date"
    return "sv_deliver" if _DELIVER.search(t) else ""


def delivery_date(comment: str, ordered: date):
    """День, на який менеджер просив доставку, або None, якщо не вказано.

    Порядок: явна дата «20.11» → день тижня «на п'ятницю» → «завтра».
    Час («до 15.00») датою не вважається: місяця 00 чи 30 не буває.
    """
    t = (comment or "").lower()
    for m in _DATE_RX.finditer(t):
        d, mo = int(m.group(1)), int(m.group(2))
        if not (1 <= d <= 31 and 1 <= mo <= 12):
            continue
        y = ordered.year
        try:
            cand = date(y, mo, d)
        except ValueError:
            continue
        if cand < ordered - timedelta(days=30):      # «05.01» у грудні — це наступний рік
            cand = date(y + 1, mo, d)
        if -1 <= (cand - ordered).days <= 30:
            return _off_holiday(cand)
    for wd, rx in enumerate(_WD_RX):
        if rx.search(t):
            ahead = (wd - ordered.weekday()) % 7 or 7
            return _off_holiday(ordered + timedelta(days=ahead))
    if "завтра" in t:
        return next_ride_day(ordered)                # сб, нд і свята не возять
    return None


def short_comment(comment: str, limit: int = 140) -> str:
    c = re.sub(r"\s+", " ", comment or "").strip()
    return c if len(c) <= limit else c[: limit - 1] + "…"


_PROMO = re.compile(r"акц|знижк|скидк|подар|пробн|сошет|каталог|\d\s*\+\s*\d|\d\s*%|%\s*\d|^-?\d+$"
                    r"|^факт$|провести сьогодні|скинь фото|напиши суму"
                    # рішення власника 27.11: «додай, доклади, вклади…» — це оператору складу, водієві не показуємо
                    r"|добав|додат|додай|долож|доклад|докин|дозбир|дозібр|вклад|вложи|поклад|положи|поклас")


def driver_comment(comment: str, limit: int = 140) -> str:
    """Лишає з коментаря менеджера те, що стосується доставки; акції й знижки — це для складу."""
    parts = [x.strip(" .") for x in re.split(r"[,;\n]|\.(?!\d)", comment or "")]   # крапку в «20.11» не чіпаємо
    keep = [x for x in parts if x and not _PROMO.search(x.lower())]
    return short_comment(", ".join(keep), limit)
