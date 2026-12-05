"""ERP: тестовый бот «XUPING Bonus TEST» — те же разделы, что у клиента, но данные из RADI ERP (не BILLZ).

Нужен, чтобы сравнить скорость: настоящий XUPING Bonus ждёт BILLZ, этот читает нашу базу сразу.
- Токен — Railway → Variables → ERP_TEST_BOT_TOKEN. Нет токена — бот просто не запускается (остальное работает).
- Клиенты — только те, кто есть в RADI ERP (продажа в ERP на этот номер). Из BILLZ ничего не переносится.
- Привязка — своя таблица erp_test_users; настоящий XUPING Bonus (shop_clients.bot_uid, clients) не трогается.
- «Спасибо за покупку» — сразу после продажи в ERP (`notify_sale` из shop.create_sale), с временем доставки.
- Работает в своём потоке со своим циклом: если бот упал / токен неверный — повтор через минуту, другие боты не страдают.
"""
import asyncio
import html
import logging
import os
import threading
import time

import config
import core

TOKEN = os.getenv("ERP_TEST_BOT_TOKEN", "").strip()
RETRY_SECONDS = 60
_st = {"app": None, "loop": None, "started": False}

T = {
    "uz": {
        "hello": "👋 Assalomu alaykum! Bu <b>XUPING Bonus TEST</b> — ma'lumotlar RADI ERP dan.\n\n"
                 "Raqamingizni yuboring 👇",
        "share": "📱 Raqamni yuborish",
        "own": "Iltimos, o'z raqamingizni tugma orqali yuboring 👇",
        "notfound": "😔 Bu raqam RADI ERP da topilmadi.\nAvval RADI ERP orqali xarid qiling — keyin /start bosing.",
        "ok": "✅ Topildi: <b>{name}</b>\nEndi bonuslar va xaridlarni ko'rishingiz mumkin 👇",
        "bonus": "💰 Bonuslar", "buys": "🧾 Xaridlar", "debt": "📝 Qarz", "lang": "🌐 Til / Язык",
        "need": "Avval /start bosing va raqamingizni yuboring.",
        "bal": "💰 <b>Bonuslar</b>\n\nBallar: <b>{bal}</b>\n{frozen}Jami xaridlar: <b>{total}</b> ({n} ta)",
        "frozen": "❄️ Muzlatilgan: <b>{sum}</b> ({date} gacha)\n",
        "nobuys": "Hali xarid yo'q.",
        "buys_t": "🧾 <b>Oxirgi xaridlar</b>",
        "check": "chek",
        "nodebt": "✅ Qarz yo'q.",
        "debt_t": "📝 Qarz: <b>{sum}</b>",
        "thanks": "🛍 <b>Xaridingiz uchun rahmat, {name}!</b>\n\nSumma: <b>{sum}</b>\n{extra}Ballar: <b>{bal}</b>\n\n🧾 {url}",
        "earned": "➕ Ball: {sum}\n", "spent": "➖ Ball bilan to'landi: {sum}\n",
        "frz": "❄️ Bonus {sum} — {date} gacha muzlatilgan\n",
        "speed": "⚡ {ms} ms", "speed_sale": "⚡ Xariddan {sec} s o'tib keldi",
        "cur": "so'm", "client": "Hurmatli mijoz",
    },
    "ru": {
        "hello": "👋 Здравствуйте! Это <b>XUPING Bonus TEST</b> — данные из RADI ERP.\n\nОтправьте свой номер 👇",
        "share": "📱 Отправить номер",
        "own": "Пожалуйста, отправьте свой номер кнопкой 👇",
        "notfound": "😔 Номер не найден в RADI ERP.\nСначала сделайте покупку через RADI ERP — потом нажмите /start.",
        "ok": "✅ Нашли: <b>{name}</b>\nТеперь можно смотреть бонусы и покупки 👇",
        "bonus": "💰 Бонусы", "buys": "🧾 Покупки", "debt": "📝 Долг", "lang": "🌐 Til / Язык",
        "need": "Сначала нажмите /start и отправьте номер.",
        "bal": "💰 <b>Бонусы</b>\n\nБаллы: <b>{bal}</b>\n{frozen}Всего покупок: <b>{total}</b> ({n} шт.)",
        "frozen": "❄️ Заморожено: <b>{sum}</b> (до {date})\n",
        "nobuys": "Покупок пока нет.",
        "buys_t": "🧾 <b>Последние покупки</b>",
        "check": "чек",
        "nodebt": "✅ Долга нет.",
        "debt_t": "📝 Долг: <b>{sum}</b>",
        "thanks": "🛍 <b>Спасибо за покупку, {name}!</b>\n\nСумма: <b>{sum}</b>\n{extra}Баллы: <b>{bal}</b>\n\n🧾 {url}",
        "earned": "➕ Начислено: {sum}\n", "spent": "➖ Оплачено баллами: {sum}\n",
        "frz": "❄️ Бонус {sum} заморожен до {date}\n",
        "speed": "⚡ {ms} мс", "speed_sale": "⚡ Пришло через {sec} с после продажи",
        "cur": "сум", "client": "Дорогой клиент",
    },
}


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS erp_test_users(user_id INTEGER PRIMARY KEY, client_id INTEGER, phone TEXT, "
                  "lang TEXT DEFAULT 'uz', created_at TEXT)")


def _user(uid: int):
    with core.db() as c:
        r = c.execute("SELECT * FROM erp_test_users WHERE user_id=?", (uid,)).fetchone()
    return dict(r) if r else None


def _lang(uid: int) -> str:
    u = _user(uid)
    return u["lang"] if u and u.get("lang") in T else "uz"


def _money(v, lang) -> str:
    return f"{int(round(v or 0)):,}".replace(",", " ") + " " + T[lang]["cur"]


def _date(s) -> str:
    s = str(s or "")
    return f"{s[8:10]}.{s[5:7]}.{s[:4]}" if len(s) >= 10 else s


def _url(token) -> str:
    return f"{config.WEBAPP_URL}/check/{token}" if token else ""


# ---------- данные из ERP (чистые функции — их же проверяет тест) ----------

def bind(uid: int, phone: str, lang: str = "uz"):
    """Номер → клиент ERP. Возвращает имя клиента или None, если в ERP такого нет."""
    import shop
    tail = shop._tail(phone)
    if len(tail) < 9:
        return None
    with core.db() as c:
        r = c.execute("SELECT * FROM shop_clients WHERE phone LIKE ?", ("%" + tail,)).fetchone()
        if not r:
            return None
        c.execute("INSERT OR REPLACE INTO erp_test_users(user_id, client_id, phone, lang, created_at) VALUES(?, ?, ?, ?, ?)",
                  (uid, r["id"], shop._phone(phone), lang, core.now().strftime(core.FMT)))
    return r["name"] or ""


def bonus_text(cid: int, lang: str) -> str:
    import shop
    t = T[lang]
    with core.db() as c:
        s = c.execute("SELECT COUNT(*), COALESCE(SUM(amount - COALESCE(discount, 0)), 0) FROM shop_sales "
                      "WHERE client_id=? AND status='ok'", (cid,)).fetchone()
    fb = shop.frozen_bonuses(cid)
    frozen = t["frozen"].format(sum=_money(sum(b["amount"] for b in fb), lang), date=_date(fb[0]["unfreeze_at"])) if fb else ""
    return t["bal"].format(bal=_money(shop.loyalty_balance(cid), lang), frozen=frozen, total=_money(s[1], lang), n=s[0])


def buys_text(cid: int, lang: str) -> str:
    t = T[lang]
    with core.db() as c:
        rows = [dict(r) for r in c.execute("SELECT s.*, p.title AS point FROM shop_sales s LEFT JOIN shop_points p "
                                           "ON p.id=s.point_id WHERE client_id=? AND status='ok' ORDER BY s.id DESC LIMIT 10", (cid,))]
        for r in rows:
            r["items"] = [dict(x) for x in c.execute("SELECT name, qty FROM shop_sale_items WHERE sale_id=?", (r["id"],))]
    if not rows:
        return t["nobuys"]
    out = [t["buys_t"]]
    for r in rows:
        line = f"\n<b>{_date(r['created_at'])} {r['created_at'][11:16]}</b> — {_money(r['amount'] - (r['discount'] or 0), lang)}"
        if r.get("point"):
            line += f" · {html.escape(r['point'])}"
        for it in r["items"][:5]:
            line += f"\n  • {html.escape(it['name'] or '')}" + (f" ×{it['qty']:g}" if (it["qty"] or 1) != 1 else "")
        if r.get("rtoken"):
            line += f"\n  <a href=\"{_url(r['rtoken'])}\">{t['check']} №{r['id']}</a>"
        out.append(line)
    return "\n".join(out)


def debt_text(cid: int, lang: str) -> str:
    with core.db() as c:
        d = c.execute("SELECT COALESCE(SUM(debt_amount), 0) FROM shop_sales WHERE client_id=? AND status='ok'",
                      (cid,)).fetchone()[0]
    return T[lang]["debt_t"].format(sum=_money(d, lang)) if d > 0.5 else T[lang]["nodebt"]


def thanks_text(sid: int):
    """Текст «спасибо за покупку» и список (user_id, lang) тестового бота для этой продажи."""
    import shop
    with core.db() as c:
        s = c.execute("SELECT s.*, sc.name AS cname FROM shop_sales s LEFT JOIN shop_clients sc ON sc.id=s.client_id "
                      "WHERE s.id=?", (sid,)).fetchone()
        if not s:
            return []
        users = [dict(r) for r in c.execute("SELECT * FROM erp_test_users WHERE client_id=?", (s["client_id"],))]
        b = c.execute("SELECT unfreeze_at FROM shop_bonus WHERE sale_id=?", (sid,)).fetchone()
    res = []
    for u in users:
        lang = u["lang"] if u["lang"] in T else "uz"
        t = T[lang]
        extra = ""
        if s["loyalty_amount"]:
            extra += t["earned"].format(sum=_money(s["loyalty_amount"], lang))
        if s["points_spent"]:
            extra += t["spent"].format(sum=_money(s["points_spent"], lang))
        if s["bonus_amount"] and s["bonus_frozen"] and b:
            extra += t["frz"].format(sum=_money(s["bonus_amount"], lang), date=_date(b["unfreeze_at"]))
        name = html.escape((s["cname"] or "").split(" ")[0]) or t["client"]
        res.append((u["user_id"], lang, t["thanks"].format(name=name, sum=_money(s["amount"] - (s["discount"] or 0), lang),
                                                            extra=extra, bal=_money(shop.loyalty_balance(s["client_id"]), lang),
                                                            url=_url(s["rtoken"]))))
    return res


# ---------- бот ----------

def _kb(lang):
    from telegram import KeyboardButton, ReplyKeyboardMarkup
    t = T[lang]
    return ReplyKeyboardMarkup([[KeyboardButton(t["bonus"]), KeyboardButton(t["buys"])],
                                [KeyboardButton(t["debt"]), KeyboardButton(t["lang"])]], resize_keyboard=True)


async def _start(update, context):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    await update.message.reply_text("Tilni tanlang / Выберите язык", reply_markup=InlineKeyboardMarkup(
        [[InlineKeyboardButton("🇺🇿 O'zbekcha", callback_data="tl:uz"), InlineKeyboardButton("🇷🇺 Русский", callback_data="tl:ru")]]))


async def _lang_cb(update, context):
    from telegram import KeyboardButton, ReplyKeyboardMarkup
    q = update.callback_query
    lang = q.data.split(":")[1] if q.data.split(":")[1] in T else "uz"
    await q.answer()
    uid = q.from_user.id
    u = _user(uid)
    if u:  # уже привязан — только сменить язык
        with core.db() as c:
            c.execute("UPDATE erp_test_users SET lang=? WHERE user_id=?", (lang, uid))
        await q.message.reply_text("✅", reply_markup=_kb(lang))
        return
    context.user_data["lang"] = lang
    await q.message.reply_text(T[lang]["hello"], parse_mode="HTML", reply_markup=ReplyKeyboardMarkup(
        [[KeyboardButton(T[lang]["share"], request_contact=True)]], resize_keyboard=True, one_time_keyboard=True))


async def _contact(update, context):
    m = update.message
    lang = context.user_data.get("lang") or _lang(m.from_user.id)
    if not m.contact or m.contact.user_id != m.from_user.id:
        await m.reply_text(T[lang]["own"])
        return
    name = await asyncio.to_thread(bind, m.from_user.id, m.contact.phone_number, lang)
    if name is None:
        await m.reply_text(T[lang]["notfound"])
        return
    await m.reply_text(T[lang]["ok"].format(name=html.escape(name) or "—"), parse_mode="HTML", reply_markup=_kb(lang))


async def _text(update, context):
    m = update.message
    uid = m.from_user.id
    t0 = time.perf_counter()
    u = await asyncio.to_thread(_user, uid)
    if not u:
        await m.reply_text(T["uz"]["need"] + "\n" + T["ru"]["need"])
        return
    lang = u["lang"] if u["lang"] in T else "uz"
    txt = (m.text or "").strip()
    fn = None
    for k, f in (("bonus", bonus_text), ("buys", buys_text), ("debt", debt_text)):
        if txt in (T["uz"][k], T["ru"][k]):
            fn = f
    if txt in (T["uz"]["lang"], T["ru"]["lang"]):
        await _start(update, context)
        return
    if not fn:
        await m.reply_text("👇", reply_markup=_kb(lang))
        return
    body = await asyncio.to_thread(fn, u["client_id"], lang)
    ms = int((time.perf_counter() - t0) * 1000)
    await m.reply_text(body + "\n\n" + T[lang]["speed"].format(ms=ms), parse_mode="HTML",
                       disable_web_page_preview=True, reply_markup=_kb(lang))


def notify_sale(sid: int) -> None:
    """Из shop.create_sale (поток кабинета): сразу отправить «спасибо за покупку» в тестовый бот. Без ожидания."""
    app, loop = _st["app"], _st["loop"]
    if not app or not loop or loop.is_closed():
        return
    t_saved = time.time()  # продажа только что сохранена
    try:
        msgs = thanks_text(sid)
    except Exception:  # noqa: BLE001 — продажа уже сохранена, тест-бот не должен ей мешать
        logging.exception("ERP тест-бот: текст продажи")
        return

    async def send():
        for uid, lang, text in msgs:
            try:
                sec = time.time() - t_saved
                await app.bot.send_message(uid, text + "\n\n" + T[lang]["speed_sale"].format(sec=f"{max(sec, 0):.1f}"),
                                           parse_mode="HTML", disable_web_page_preview=True)
            except Exception as e:  # noqa: BLE001
                logging.warning("ERP тест-бот: не отправилось %s: %s", uid, e)
    asyncio.run_coroutine_threadsafe(send(), loop)


def _run_once():
    from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app = Application.builder().token(TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", _start))
    app.add_handler(CallbackQueryHandler(_lang_cb, pattern=r"^tl:"))
    app.add_handler(MessageHandler(filters.CONTACT, _contact))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _text))
    _st["app"], _st["loop"] = app, loop
    try:
        app.run_polling(stop_signals=None, close_loop=False, drop_pending_updates=True)
    finally:
        _st["app"] = None
        loop.close()


def _forever():
    while True:
        try:
            _run_once()
            logging.warning("ERP тест-бот остановился — повтор через %s с", RETRY_SECONDS)
        except Exception as e:  # noqa: BLE001 — тест-бот не должен мешать основным ботам
            logging.error("❌ ERP тест-бот не запустился (проверьте ERP_TEST_BOT_TOKEN): %s: %s", type(e).__name__, e)
        time.sleep(RETRY_SECONDS)


def start() -> None:
    """Запуск в фоне (из main.py). Без токена — ничего не делает."""
    if not TOKEN or _st["started"]:
        return
    _st["started"] = True
    init()
    threading.Thread(target=_forever, daemon=True, name="erp-testbot").start()
