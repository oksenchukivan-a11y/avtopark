"""Короткі повідомлення бота (рішення власника 28.11: «забагато тексту, перекриває пів екрана — дай згорнуте,
розгорну сам»). У чаті — два-три рядки підсумку, подробиці — кнопками: натиснув — розгорнулось, ще раз — згорнулось."""
import json
import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from . import store

log = logging.getLogger("reys")
router = Router(name="reys_fold")      # без списку тестувальників: підсумок отримує й касир, а він рейсом не користується
LIMIT = 3900                            # Telegram приймає до 4096 знаків разом із розміткою
KEEP_DAYS = 14


def init():
    with store.db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS reys_fold(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, msg_id INTEGER, head TEXT NOT NULL,
            parts TEXT NOT NULL, open INTEGER DEFAULT -1, ts TEXT)""")
        c.execute("DELETE FROM reys_fold WHERE ts < datetime('now', ?)", (f"-{KEEP_DAYS} days",))


def _kb(fid, parts, opened):
    rows, row = [], []
    for k, (label, _) in enumerate(parts):
        row.append(InlineKeyboardButton(text=("▲ " if k == opened else "") + label[:28], callback_data=f"r:fd:{fid}:{k}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def _text(head, parts, opened):
    if not 0 <= opened < len(parts):
        return head
    body = parts[opened][1]
    if len(head) + len(body) > LIMIT:                   # довгий список обрізаємо по цілому рядку, розмітку не рвемо
        cut = body[:LIMIT - len(head)].rsplit("\n", 1)[0]
        body = cut + ("</blockquote>" if cut.count("<blockquote>") > cut.count("</blockquote>") else "") + "\n… далі не вмістилось"
    return head + "\n\n" + body


def plain(head, parts):
    """Те саме одним текстом — для місць, де кнопок немає."""
    return "\n\n".join([head] + [body for _, body in parts])


async def send(bot, chat_id, head, parts):
    """Шле підсумок із кнопками-розгортками. parts — [(підпис кнопки, текст розділу)]. Повертає надіслане повідомлення."""
    parts = [(str(a), str(b)) for a, b in parts if b]
    with store.db() as c:
        fid = c.execute("INSERT INTO reys_fold(chat_id, head, parts, ts) VALUES(?,?,?,datetime('now'))",
                        (chat_id, head, json.dumps(parts, ensure_ascii=False))).lastrowid
    msg = await bot.send_message(chat_id, head, reply_markup=_kb(fid, parts, -1), parse_mode="HTML")
    with store.db() as c:
        c.execute("UPDATE reys_fold SET msg_id=? WHERE id=?", (getattr(msg, "message_id", None), fid))
    return msg


@router.callback_query(F.data.startswith("r:fd:"))
async def cb_fold(cb: CallbackQuery):
    try:
        _, _, fid, k = cb.data.split(":")
        fid, k = int(fid), int(k)
    except ValueError:
        return await cb.answer()
    with store.db() as c:
        r = c.execute("SELECT chat_id, head, parts, open FROM reys_fold WHERE id=?", (fid,)).fetchone()
    if not r or r["chat_id"] != cb.from_user.id:        # чуже повідомлення не розгорнути, навіть знаючи номер
        return await cb.answer("Це повідомлення вже застаріло", show_alert=False)
    parts = [tuple(x) for x in json.loads(r["parts"])]
    opened = -1 if r["open"] == k else k                # повторне натискання згортає
    with store.db() as c:
        c.execute("UPDATE reys_fold SET open=? WHERE id=?", (opened, fid))
    await cb.answer()
    try:
        await cb.message.edit_text(_text(r["head"], parts, opened), reply_markup=_kb(fid, parts, opened), parse_mode="HTML")
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            log.warning("reys: розгортка не оновилась: %s", e)
