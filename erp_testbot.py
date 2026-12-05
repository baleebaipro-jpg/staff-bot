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
BOT_NAME = "XUPING Bonus TEST"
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
        "cur": "so'm", "client": "Hurmatli mijoz", "app": "📱 Kabinet",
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
        "cur": "сум", "client": "Дорогой клиент", "app": "📱 Кабинет",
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
    from telegram import WebAppInfo
    return ReplyKeyboardMarkup([[KeyboardButton(t["app"], web_app=WebAppInfo(url=app_url()))],
                                [KeyboardButton(t["bonus"]), KeyboardButton(t["buys"])],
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


async def _setup(app):
    """Старую кнопку мини-приложения (от прежнего бота) — заменить на кабинет ERP; имя бота — «XUPING Bonus TEST»."""
    from telegram import MenuButtonWebApp, WebAppInfo
    try:
        await app.bot.set_chat_menu_button(menu_button=MenuButtonWebApp("Kabinet", WebAppInfo(url=app_url())))
    except Exception as e:  # noqa: BLE001
        logging.warning("ERP тест-бот: кнопка меню: %s", e)
    try:
        if (await app.bot.get_my_name()).name != BOT_NAME:
            await app.bot.set_my_name(BOT_NAME)
    except Exception as e:  # noqa: BLE001 — имя меняется не чаще нескольких раз в день
        logging.warning("ERP тест-бот: имя: %s", e)


def _run_once():
    from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app = Application.builder().token(TOKEN).concurrent_updates(True).post_init(_setup).build()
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


# ---------- мини-приложение (/erptest) ----------

def app_url() -> str:
    return f"{config.WEBAPP_URL}/erptest"


def check_init(init_data: str):
    """Подпись Telegram от тестового бота → id пользователя (или None)."""
    import hashlib
    import hmac
    from urllib.parse import parse_qsl
    if not TOKEN or not init_data:
        return None
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received = pairs.pop("hash", None)
    if not received:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), received):
        return None
    if time.time() - int(pairs.get("auth_date", 0) or 0) > 86400:
        return None
    try:
        import json
        return int(json.loads(pairs.get("user") or "{}").get("id") or 0) or None
    except (ValueError, TypeError):
        return None


def me_data(uid: int) -> dict:
    """Всё для мини-приложения одним запросом — только из базы RADI ERP."""
    import erp_clients
    import shop
    t0 = time.perf_counter()
    u = _user(uid)
    if not u:
        return {"linked": False, "lang": "uz"}
    cid = u["client_id"]
    month = core.now().strftime("%Y-%m")
    with core.db() as c:
        cl = c.execute("SELECT * FROM shop_clients WHERE id=?", (cid,)).fetchone()
        rows = [dict(r) for r in c.execute("SELECT s.*, p.title AS point FROM shop_sales s LEFT JOIN shop_points p ON p.id=s.point_id "
                                           "WHERE client_id=? AND status IN ('ok', 'return') ORDER BY s.id DESC", (cid,))]
        items = {}
        if rows:
            for r in c.execute("SELECT * FROM shop_sale_items WHERE sale_id IN (%s)" % ",".join(str(r["id"]) for r in rows[:50])):
                items.setdefault(r["sale_id"], []).append({"name": r["name"], "qty": r["qty"], "price": r["price"]})
        paid = erp_clients._paid_map(c)
    net = lambda r: (r["amount"] - (r["discount"] or 0)) * (-1 if r["status"] == "return" else 1)
    fb = shop.frozen_bonuses(cid)
    debts = [erp_clients._debt_row(r, paid, {}) for r in rows if r["status"] == "ok" and (r["debt_amount"] or 0) > 0]
    debts = [d for d in debts if d["state"] != "paid"]
    res = {"linked": True, "lang": u["lang"] if u["lang"] in T else "uz", "name": (cl["name"] if cl else "") or "",
           "phone": u["phone"] or "", "points": shop.loyalty_balance(cid),
           "frozen": sum(b["amount"] for b in fb), "frozen_until": _date(fb[0]["unfreeze_at"]) if fb else "",
           "total": sum(net(r) for r in rows), "count": sum(1 for r in rows if r["status"] == "ok"),
           "month": sum(net(r) for r in rows if r["created_at"][:7] == month),
           "month_count": sum(1 for r in rows if r["status"] == "ok" and r["created_at"][:7] == month),
           "sales": [{"id": r["id"], "date": _date(r["created_at"]), "time": r["created_at"][11:16], "sum": net(r),
                      "ret": r["status"] == "return", "point": r.get("point") or "", "loyalty": r["loyalty_amount"] or 0,
                      "items": items.get(r["id"], []), "url": _url(r["rtoken"])} for r in rows[:50]],
           "debts": [{"sale_id": d["sale_id"], "left": d["left"], "amount": d["amount"], "paid": d["paid"], "due": d["due"],
                      "overdue": d["state"] == "overdue"} for d in debts],
           "debt": round(sum(d["left"] for d in debts), 2)}
    res["ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return res


PAGE = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>XUPING Bonus TEST</title><script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,Segoe UI,Roboto,sans-serif;background:#07060d;color:#f4f1ff;
 background-image:radial-gradient(circle at 85% -10%,rgba(139,92,246,.35),transparent 50%)}
.w{max-width:520px;margin:0 auto;padding:16px 14px 40px}.top{display:flex;justify-content:space-between;align-items:center;margin:6px 2px 14px}
h1{font-size:24px;margin:0}.tag{font-size:11px;font-weight:800;padding:4px 9px;border-radius:99px;background:rgba(52,211,153,.16);color:#34d399}
.card{background:rgba(255,255,255,.05);border:1px solid rgba(167,139,250,.2);border-radius:20px;padding:16px;margin-bottom:12px}
.big{background:linear-gradient(135deg,#7c3aed,#4f46e5);border:none}.big .l{opacity:.85;font-size:13px}.big b{font-size:34px;display:block;margin-top:4px}
.g2{display:grid;grid-template-columns:1fr 1fr;gap:10px}.g2 .card{margin:0}.l{color:#a79fc6;font-size:12.5px}.v{font-size:19px;font-weight:800;margin-top:4px}
.h{font-weight:800;font-size:17px;margin:18px 4px 8px}.row{padding:12px 0;border-top:1px solid rgba(255,255,255,.08);cursor:pointer}.row:first-child{border-top:none}
.f{display:flex;justify-content:space-between;gap:10px}.s{color:#b9a2ff;font-weight:800}.red{color:#f87171}.grn{color:#34d399}.it{color:#a79fc6;font-size:13px;margin-top:4px}
.ms{text-align:center;color:#34d399;font-size:12.5px;margin-top:16px}.e{text-align:center;color:#a79fc6;padding:30px 10px;line-height:1.6}
.sub{color:#a79fc6;font-size:13px;margin:-10px 2px 14px}
</style></head><body><div class="w" id="app"><div class="e">⏳</div></div>
<script>
const tg = window.Telegram && Telegram.WebApp; if (tg) { tg.ready(); tg.expand(); try { tg.setHeaderColor("#07060d"); tg.setBackgroundColor("#07060d"); } catch (e) {} }
const L = {
 uz: {pts: "Bonus ballaringiz", frz: "Muzlatilgan", till: "gacha", total: "Jami xaridlar", month: "Shu oy", n: "ta", buys: "Xaridlar", none: "Hali xarid yo'q",
  debt: "Qarz", due: "muddat", paid: "to'langan", ret: "Qaytarish", ms: "⚡ RADI ERP dan {ms} ms da yuklandi (jami {all} ms)", check: "Chekni ochish ›",
  nolink: "Avval botda /start bosing va raqamingizni yuboring.", err: "Botdagi «📱 Kabinet» tugmasi orqali oching.", cur: "so'm"},
 ru: {pts: "Ваши бонусные баллы", frz: "Заморожено", till: "до", total: "Всего покупок", month: "Этот месяц", n: "шт.", buys: "Покупки", none: "Покупок пока нет",
  debt: "Долг", due: "до", paid: "оплачено", ret: "Возврат", ms: "⚡ Загружено из RADI ERP за {ms} мс (всего {all} мс)", check: "Открыть чек ›",
  nolink: "Сначала нажмите /start в боте и отправьте номер.", err: "Откройте через кнопку «📱 Кабинет» в боте.", cur: "сум"}};
const esc = s => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const m = v => Math.round(v || 0).toLocaleString("ru-RU");
const open = u => { try { tg.openLink(u); } catch (e) { location.href = u; } };
(async () => {
  const t0 = performance.now(), A = document.getElementById("app");
  let d; try { const r = await fetch("/api/erptest/me", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({initData: tg ? tg.initData : ""})}); d = await r.json(); if (!r.ok) throw 0; }
  catch (e) { A.innerHTML = `<div class="e">${L.uz.err}<br>${L.ru.err}</div>`; return; }
  const t = L[d.lang] || L.uz;
  if (!d.linked) { A.innerHTML = `<div class="e">${t.nolink}</div>`; return; }
  A.innerHTML = `<div class="top"><h1>${esc(d.name || "XUPING")}</h1><span class="tag">TEST · RADI ERP</span></div><div class="sub">${esc(d.phone)}</div>
   <div class="card big"><div class="l">${t.pts}</div><b>${m(d.points)} <small style="font-size:16px">${t.cur}</small></b>
    ${d.frozen ? `<div class="l" style="margin-top:6px">🧊 ${t.frz}: ${m(d.frozen)} · ${t.till} ${d.frozen_until}</div>` : ""}</div>
   <div class="g2"><div class="card"><div class="l">${t.total}</div><div class="v">${m(d.total)}</div><div class="l">${d.count} ${t.n}</div></div>
    <div class="card"><div class="l">${t.month}</div><div class="v">${m(d.month)}</div><div class="l">${d.month_count} ${t.n}</div></div></div>
   ${d.debts.length ? `<div class="h red">📝 ${t.debt}: ${m(d.debt)} ${t.cur}</div><div class="card">${d.debts.map(x => `<div class="row" style="cursor:default">
     <div class="f"><b>№${x.sale_id}</b><b class="red">${m(x.left)}</b></div><div class="it">${t.due} ${x.due}${x.overdue ? " ⚠️" : ""}${x.paid ? ` · ${t.paid} ${m(x.paid)} / ${m(x.amount)}` : ""}</div></div>`).join("")}</div>` : ""}
   <div class="h">🧾 ${t.buys}</div><div class="card">${d.sales.length ? d.sales.map(x => `<div class="row" ${x.url ? `data-u="${esc(x.url)}"` : ""}>
     <div class="f"><b>${x.date} ${x.time}</b><span class="s ${x.ret ? "red" : ""}">${x.ret ? t.ret + " " : ""}${m(x.sum)}</span></div>
     ${x.items.length ? `<div class="it">${x.items.slice(0, 4).map(i => "• " + esc(i.name) + (i.qty > 1 ? " ×" + i.qty : "")).join("<br>")}</div>` : ""}
     <div class="it">${[esc(x.point), x.loyalty ? `<span class="grn">+${m(x.loyalty)}</span>` : "", x.url ? t.check : ""].filter(Boolean).join(" · ")}</div></div>`).join("") : `<div class="e">${t.none}</div>`}</div>
   <div class="ms">${t.ms.replace("{ms}", d.ms).replace("{all}", Math.round(performance.now() - t0))}</div>`;
  A.querySelectorAll("[data-u]").forEach(b => b.onclick = () => open(b.dataset.u));
})();
</script></body></html>"""
