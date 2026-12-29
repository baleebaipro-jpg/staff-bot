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
import re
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
        "hello": "👋 Assalomu alaykum! RADI Hamyon'ga xush kelibsiz 💗\nBonuslaringiz, xaridlaringiz va qarzingiz — hamyonda.\n"
                 "Ochish uchun «👛 Hamyon» tugmasini bosing 👇",
        "wallet": "👛 Hamyoningiz: bonuslar, xaridlar va qarz — bir joyda 👇", "open": "👛 Hamyonni ochish",
        "notfound": "🔒 Bu raqam mijozlar bazamizda topilmadi.\nHamyon faqat RADI mijozlari uchun. Xarid qilganingizdan so'ng qayta urinib ko'ring 💗",
        "ok": "✅ <b>{name}</b>, hamyoningiz tayyor!",
        "bonus": "💰 Bonuslar", "buys": "🧾 Xaridlar", "debt": "📝 Qarz", "lang": "🌐 Til / Язык",
        "bal": "💰 <b>Bonuslar</b>\n\nBallar: <b>{bal}</b>\n{frozen}Jami xaridlar: <b>{total}</b> ({n} ta)",
        "frozen": "❄️ Muzlatilgan: <b>{sum}</b> ({date} gacha)\n",
        "nobuys": "Hali xarid yo'q.",
        "buys_t": "🧾 <b>Oxirgi xaridlar</b>",
        "check": "chek",
        "nodebt": "✅ Qarz yo'q.",
        "rem": {3: "⏰ <b>Eslatma:</b> 3 kundan keyin qarz to'lash muddati.", 1: "⏰ <b>Eslatma:</b> ertaga qarz to'lash muddati.",
                0: "⏰ <b>Bugun qarz to'lash muddati.</b>", -5: "⚠️ <b>Qarz muddati 5 kun oldin o'tgan.</b> Iltimos, to'lang."},
        "rem_row": "Xarid №{id} · {date}: <b>{left}</b> · muddati {due}",
        "debt_t": "📝 Qarz: <b>{sum}</b>",
        "debt_all": "📝 <b>Jami qarzingiz: {sum}</b>", "debt_row": "• №{id} · {date}: <b>{left}</b>{of} · muddati {due}{late}",
        "debt_of": " ({amount} dan)", "late": " ⚠️ muddati o'tgan",
        "debt_new": "📝 Qarzga: <b>{sum}</b> · muddati {due}", "pay_ok": "✅ <b>To'lov qabul qilindi: {sum}</b>",
        "pay_left": "Qolgan qarz: <b>{sum}</b>", "pay_done": "🎉 <b>Qarzingiz to'liq yopildi!</b> Rahmat!",
        "thanks": "🛍 <b>Xaridingiz uchun rahmat, {name}!</b>\n\nSumma: <b>{sum}</b>\n{extra}Ballar: <b>{bal}</b>", "check_btn": "🧾 Chek",
        "earned": "➕ Ball: {sum}\n", "spent": "➖ Ball bilan to'landi: {sum}\n",
        "frz": "❄️ Bonus {sum} — {date} gacha muzlatilgan\n",
        "rel": "🎉 <b>Bonusingiz muzdan chiqdi: {sum}</b>\nEndi xaridda ishlatishingiz mumkin. Ballar: <b>{bal}</b>",
        "speed": "⚡ {ms} ms", "speed_sale": "⚡ Xariddan {sec} s o'tib keldi",
        "cur": "so'm", "client": "Hurmatli mijoz", "app": "👛 Hamyon",
    },
    "ru": {
        "hello": "👋 Здравствуйте! Добро пожаловать в RADI Hamyon 💗\nВаши бонусы, покупки и долг — в кошельке.\n"
                 "Нажмите «👛 Hamyon», чтобы открыть 👇",
        "wallet": "👛 Ваш кошелёк: бонусы, покупки и долг — в одном месте 👇", "open": "👛 Открыть Hamyon",
        "notfound": "🔒 Этот номер не найден в базе наших клиентов.\nHamyon — только для клиентов RADI. Попробуйте снова после покупки 💗",
        "ok": "✅ <b>{name}</b>, ваш кошелёк готов!",
        "bonus": "💰 Бонусы", "buys": "🧾 Покупки", "debt": "📝 Долг", "lang": "🌐 Til / Язык",
        "bal": "💰 <b>Бонусы</b>\n\nБаллы: <b>{bal}</b>\n{frozen}Всего покупок: <b>{total}</b> ({n} шт.)",
        "frozen": "❄️ Заморожено: <b>{sum}</b> (до {date})\n",
        "nobuys": "Покупок пока нет.",
        "buys_t": "🧾 <b>Последние покупки</b>",
        "check": "чек",
        "nodebt": "✅ Долга нет.",
        "rem": {3: "⏰ <b>Напоминание:</b> через 3 дня срок оплаты долга.", 1: "⏰ <b>Напоминание:</b> завтра срок оплаты долга.",
                0: "⏰ <b>Сегодня срок оплаты долга.</b>", -5: "⚠️ <b>Срок оплаты долга прошёл 5 дней назад.</b> Пожалуйста, оплатите."},
        "rem_row": "Покупка №{id} · {date}: <b>{left}</b> · срок {due}",
        "debt_t": "📝 Долг: <b>{sum}</b>",
        "debt_all": "📝 <b>Общий долг: {sum}</b>", "debt_row": "• №{id} от {date}: <b>{left}</b>{of} · срок {due}{late}",
        "debt_of": " (из {amount})", "late": " ⚠️ просрочен",
        "debt_new": "📝 В долг: <b>{sum}</b> · срок {due}", "pay_ok": "✅ <b>Оплата принята: {sum}</b>",
        "pay_left": "Осталось оплатить: <b>{sum}</b>", "pay_done": "🎉 <b>Долг полностью погашен!</b> Спасибо!",
        "thanks": "🛍 <b>Спасибо за покупку, {name}!</b>\n\nСумма: <b>{sum}</b>\n{extra}Баллы: <b>{bal}</b>", "check_btn": "🧾 Чек",
        "earned": "➕ Начислено: {sum}\n", "spent": "➖ Оплачено баллами: {sum}\n",
        "frz": "❄️ Бонус {sum} заморожен до {date}\n",
        "rel": "🎉 <b>Бонус разморожен: {sum}</b>\nТеперь его можно потратить на покупку. Баллы: <b>{bal}</b>",
        "speed": "⚡ {ms} мс", "speed_sale": "⚡ Пришло через {sec} с после продажи",
        "cur": "сум", "client": "Дорогой клиент", "app": "👛 Hamyon",
    },
}


def init() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS erp_test_users(user_id INTEGER PRIMARY KEY, client_id INTEGER, phone TEXT, "
                  "lang TEXT DEFAULT 'uz', created_at TEXT)")
        if "erp_trial" not in {r[1] for r in c.execute("PRAGMA table_info(shop_clients)")}:
            c.execute("ALTER TABLE shop_clients ADD COLUMN erp_trial INTEGER DEFAULT 0")
        if "menu_at" not in {r[1] for r in c.execute("PRAGMA table_info(erp_test_users)")}:  # когда показано меню с «👛 Hamyon»
            c.execute("ALTER TABLE erp_test_users ADD COLUMN menu_at TEXT")


# ---------- компании: тестовый бот — только RADI; XUPING Bonus «пробно из ERP» — только XUPING ----------
XUPING_CO = 1  # компания по умолчанию (всё, что было до компаний)


def radi_co() -> int:
    with core.db() as c:
        r = c.execute("SELECT id FROM shop_companies WHERE upper(title)='RADI'").fetchone()
    return r[0] if r else 2


def points(cid: int, co: int) -> float:
    """Баллы клиента в одной компании (у каждой компании свои — shop_loyalty.company_id)."""
    import shop
    return shop.loyalty_balance(cid, co)


def frozen(cid: int, co: int) -> list:
    import shop
    return shop.frozen_bonuses(cid, co)


def notify_bonus_up(db, cid: int, key: str, **kw) -> int:
    """XUPING Bonus: поздравление клиенту, когда бонус увеличили вручную (key: bonus_up — замороженный бонус договора,
    points_up — баллы). Только клиенты XUPING, зарегистрированные в боте; кнопка кабинета."""
    import i18n
    uid = xp_bot_uid(int(cid))
    if not uid:
        return 0
    cl = db.execute("SELECT lang, step FROM clients WHERE user_id=?", (uid,)).fetchone()
    if not cl or cl["step"] != "done":
        return 0
    lang = cl["lang"] or "uz"
    if key == "bonus_up" and isinstance(kw.get("c"), dict):  # «по договору №…» на языке клиента
        x = kw["c"]
        kw["c"] = ({"uz": "Shartnoma №{n}", "ru": "договору №{n}", "en": "contract #{n}"} if x.get("contract")
                   else {"uz": "Xarid №{n}", "ru": "покупке №{n}", "en": "purchase #{n}"}).get(lang, "Shartnoma №{n}").format(
            n=x.get("contract") or x.get("id"))
    db.execute("INSERT INTO outbox(chat_id, text, markup, via) VALUES(?, ?, 'client_cab', 'client')", (uid, i18n.t(lang, key, **kw)))
    return 1


def notify_cashback_up(c, cid: int, old, new) -> int:
    """XUPING Bonus: личный % кэшбэка клиента (компания XUPING) стал выше — сообщение клиенту в бот с кнопкой кабинета.
    old / new — личный % до и после (None — общий из настроек). Только при повышении. Возвращает, скольким отправлено."""
    import shop
    d = float(shop.settings().get("loyalty_pct") or 0)
    o = d if old is None else float(old)
    n = d if new is None else float(new)
    if n <= o:
        return 0
    uid = xp_bot_uid(int(cid))  # как «Спасибо за покупку» — всем клиентам XUPING в боте
    uids = {uid} if uid else set()
    fmt = lambda x: f"{x:g}".replace(".", ",")
    sent = 0
    for uid in uids:
        cl = c.execute("SELECT lang, step FROM clients WHERE user_id=?", (uid,)).fetchone()
        if not cl or cl["step"] != "done":
            continue  # не зарегистрирован в XUPING Bonus
        import i18n
        c.execute("INSERT INTO outbox(chat_id, text, markup, via) VALUES(?, ?, 'client_cab', 'client')",
                  (uid, i18n.t(cl["lang"], "cashback_up", old=fmt(o), new=fmt(n))))
        sent += 1
    return sent


def trial_client(uid: int):
    """XUPING Bonus «пробно из ERP»: клиент ERP с включённой галочкой — по номеру из бота (или привязке bot_uid)."""
    import shop
    with core.db() as c:
        r = c.execute("SELECT phone FROM clients WHERE user_id=?", (uid,)).fetchone()
        t = shop._tail(r["phone"]) if r and r["phone"] else ""
        x = None
        if len(t) >= 9:
            x = c.execute("SELECT id FROM shop_clients WHERE erp_trial>0 AND (phone LIKE ? OR phone2 LIKE ?)", ("%" + t, "%" + t)).fetchone()
        if not x:
            x = c.execute("SELECT id FROM shop_clients WHERE erp_trial>0 AND bot_uid=?", (uid,)).fetchone()
    return x[0] if x else None


def trial_cabinet(uid: int):
    """XUPING Bonus «пробно из ERP»: цифры для обычного кабинета клиента (как из BILLZ, но из RADI ERP, компания XUPING).
    None — клиенту пробно не включено."""
    import erp_clients
    cid = trial_client(uid)
    if not cid:
        return None
    co = XUPING_CO
    with core.db() as c:
        cl = c.execute("SELECT * FROM shop_clients WHERE id=?", (cid,)).fetchone()
        rows = [dict(r) for r in c.execute("SELECT s.*, p.title AS point FROM shop_sales s LEFT JOIN shop_points p ON p.id=s.point_id "
                                           "WHERE client_id=? AND status IN ('ok', 'return') AND s.company_id=? ORDER BY s.id DESC", (cid, co))]
        paid = erp_clients._paid_map(c)
        tk = erp_clients._tier_of(cl, *erp_clients._tier_maps(c)) if cl else "bronza"
    net = lambda r: (r["amount"] - (r["discount"] or 0)) * (-1 if r["status"] == "return" else 1)
    fb = frozen(cid, co)
    debts = [erp_clients._debt_row(r, paid, {}) for r in rows if r["status"] == "ok" and (r["debt_amount"] or 0) > 0]
    debts = [d for d in debts if d["state"] != "paid"]
    return {"client_id": cid, "tier": tk, "purchases": sum(net(r) for r in rows), "points": points(cid, co),
            "frozen": sum(b["amount"] for b in fb), "frozen_until": (fb[0]["unfreeze_at"] or "")[:10] if fb else "",
            "debt": round(sum(d["left"] for d in debts), 2),
            "items": [{"date": (r["created_at"] or "")[:16], "shop": r.get("point") or "", "total": abs(net(r)),
                       "type": "RETURN" if r["status"] == "return" else "SALE"} for r in rows],
            "debts": sorted([{"left": d["left"], "amount": d["amount"], "paid": d["paid"], "due": d["due_iso"] or None,
                              "order": d["sale_id"], "overdue": d["state"] == "overdue"} for d in debts], key=lambda x: x["due"] or "9999")}


# erp_trial: 0 — BILLZ; 1 — «пробно» включено вручную в карточке (и «спасибо за покупку» из ERP);
# 2 — переведён кнопкой «Все клиенты XUPING → ERP» (Настройки): кабинет из ERP, «спасибо» — как раньше (из BILLZ, без двойных)
def all_on() -> bool:
    return bool((core.flag_json("erp_trial_all") or {}).get("on"))


def set_all(on: bool) -> int:
    """Настройки → «Перевести всех клиентов XUPING в ERP»: всем клиентам с покупками XUPING — erp_trial=2, новым — тоже
    (shop.create_sale → mark_new). Выключить — вернуть 2 → 0 (ручные «пробно» = 1 не трогаем). Возвращает, скольких затронуло."""
    init()
    core.flag_json("erp_trial_all", {"on": bool(on), "at": core.now().strftime(core.FMT)})
    with core.db() as c:
        if on:
            return c.execute("UPDATE shop_clients SET erp_trial=2 WHERE COALESCE(erp_trial, 0)=0 AND id IN "
                             "(SELECT client_id FROM shop_sales WHERE company_id=? AND status='ok')", (XUPING_CO,)).rowcount
        return c.execute("UPDATE shop_clients SET erp_trial=0 WHERE erp_trial=2").rowcount


def all_stats() -> dict:
    init()
    with core.db() as c:
        n = c.execute("SELECT COUNT(DISTINCT client_id) FROM shop_sales WHERE company_id=? AND status='ok'", (XUPING_CO,)).fetchone()[0]
        on = c.execute("SELECT COUNT(*) FROM shop_clients WHERE erp_trial>0 AND id IN "
                       "(SELECT client_id FROM shop_sales WHERE company_id=? AND status='ok')", (XUPING_CO,)).fetchone()[0]
    return {"on": all_on(), "total": n, "erp": on}


def mark_new(cid: int, co: int) -> None:
    """Новая продажа XUPING: если «все клиенты XUPING → ERP» включено — и этот клиент тоже (erp_trial=2)."""
    if co == XUPING_CO and all_on():
        with core.db() as c:
            c.execute("UPDATE shop_clients SET erp_trial=2 WHERE id=? AND COALESCE(erp_trial, 0)=0", (cid,))


def xp_bot_uid(cid: int):
    """Клиент ERP в настоящем XUPING Bonus (без пробного режима): привязка bot_uid или номер. None — в боте нет."""
    import shop
    with core.db() as c:
        r = c.execute("SELECT phone, phone2, bot_uid FROM shop_clients WHERE id=?", (cid,)).fetchone()
        if not r:
            return None
        if r["bot_uid"] and c.execute("SELECT 1 FROM clients WHERE user_id=?", (r["bot_uid"],)).fetchone():
            return r["bot_uid"]
        for p in (r["phone"], r["phone2"]):
            t = shop._tail(p)
            if len(t) >= 9:
                x = c.execute("SELECT user_id FROM clients WHERE phone LIKE ? ORDER BY user_id LIMIT 1", ("%" + t,)).fetchone()
                if x:
                    return x[0]
    return None


def xp_send(cid: int, make) -> bool:
    """Сообщение клиенту компании XUPING в бот XUPING Bonus (outbox, via=client). make(lang) → текст (uz / ru)."""
    uid = xp_bot_uid(cid)
    if not uid:
        return False
    with core.db() as c:
        r = c.execute("SELECT lang FROM clients WHERE user_id=?", (uid,)).fetchone()
        lang = (r["lang"] if r else "") or "uz"
        lang = lang if lang in T else ("ru" if lang == "en" else "uz")
        text = make(lang)
        if not text:
            return False
        text = re.sub(r"</?(b|i|code)>", "", text)  # outbox шлёт простым текстом — без значков <b>
        c.execute("INSERT INTO outbox(chat_id, text, via) VALUES(?, ?, 'client')", (uid, text))
    return True


def trial_bot_uid(cid: int, manual_only: bool = False):
    """Кому в XUPING Bonus писать по клиенту ERP с пробным режимом: привязка bot_uid или номер из бота. None — пробно выключено.
    manual_only — только включённым вручную (erp_trial=1): «спасибо за покупку» из ERP."""
    import shop
    with core.db() as c:
        r = c.execute("SELECT phone, phone2, bot_uid, erp_trial FROM shop_clients WHERE id=?", (cid,)).fetchone()
        if not r or not r["erp_trial"] or (manual_only and r["erp_trial"] != 1):
            return None
        if r["bot_uid"] and c.execute("SELECT 1 FROM clients WHERE user_id=?", (r["bot_uid"],)).fetchone():
            return r["bot_uid"]
        for p in (r["phone"], r["phone2"]):
            t = shop._tail(p)
            if len(t) >= 9:
                x = c.execute("SELECT user_id FROM clients WHERE phone LIKE ? ORDER BY user_id LIMIT 1", ("%" + t,)).fetchone()
                if x:
                    return x[0]
    return None


def _user(uid: int):
    with core.db() as c:
        r = c.execute("SELECT * FROM erp_test_users WHERE user_id=?", (uid,)).fetchone()
    return dict(r) if r else None


def _lang(uid: int) -> str:
    u = _user(uid)
    return u["lang"] if u and u.get("lang") in T else ("ru" if u and u.get("lang") == "en" else "uz")


def _money(v, lang) -> str:
    return f"{int(round(v or 0)):,}".replace(",", " ") + " " + T[lang]["cur"]


def _months6(rows, month: str, net) -> list:
    """[{"m": "2026-12", "sum": …, "n": …}] — 6 месяцев по порядку, последний — текущий."""
    y, mo = int(month[:4]), int(month[5:7])
    keys = []
    for i in range(5, -1, -1):
        k = (mo - 1 - i) % 12 + 1
        keys.append(f"{y + (mo - 1 - i) // 12}-{k:02d}")
    out = {k: {"m": k, "sum": 0, "n": 0} for k in keys}
    for r in rows:
        k = (r["created_at"] or "")[:7]
        if k in out:
            out[k]["sum"] += net(r)
            out[k]["n"] += 1 if r["status"] == "ok" else 0
    return [out[k] for k in keys]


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
        r = shop.by_phone(c, tail)
        if not r or not c.execute("SELECT 1 FROM shop_client_co WHERE client_id=? AND company_id=? AND hidden=0", (r["id"], radi_co())).fetchone():
            return None  # тестовый бот — только клиенты компании RADI
        c.execute("INSERT INTO erp_test_users(user_id, client_id, phone, lang, created_at) VALUES(?, ?, ?, ?, ?) "
                  "ON CONFLICT(user_id) DO UPDATE SET client_id=excluded.client_id, phone=excluded.phone, lang=excluded.lang",
                  (uid, r["id"], shop._phone(phone), lang, core.now().strftime(core.FMT)))
    return r["name"] or ""


def bonus_text(cid: int, lang: str, co: int = None) -> str:
    t, co = T[lang], co or radi_co()
    with core.db() as c:
        s = c.execute("SELECT COUNT(*), COALESCE(SUM(amount - COALESCE(discount, 0)), 0) FROM shop_sales "
                      "WHERE client_id=? AND status='ok' AND company_id=?", (cid, co)).fetchone()
    fb = frozen(cid, co)
    fz = t["frozen"].format(sum=_money(sum(b["amount"] for b in fb), lang), date=_date(fb[0]["unfreeze_at"])) if fb else ""
    return t["bal"].format(bal=_money(points(cid, co), lang), frozen=fz, total=_money(s[1], lang), n=s[0])


def buys_text(cid: int, lang: str, co: int = None) -> str:
    t, co = T[lang], co or radi_co()
    with core.db() as c:
        rows = [dict(r) for r in c.execute("SELECT s.*, p.title AS point FROM shop_sales s LEFT JOIN shop_points p "
                                           "ON p.id=s.point_id WHERE client_id=? AND status='ok' AND s.company_id=? ORDER BY s.id DESC LIMIT 10", (cid, co))]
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


def open_debts(cid: int, co: int = None) -> list:
    """Непогашенные покупки в долг клиента (с учётом оплат): [{sale_id, date, due, amount, paid, left, state}]."""
    import erp_clients
    with core.db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM shop_sales WHERE client_id=? AND status='ok' AND debt_amount>0 "
                                           "AND company_id=? ORDER BY COALESCE(debt_due, created_at), id", (cid, co or radi_co()))]
        paid = erp_clients._paid_map(c)
    return [d for d in (erp_clients._debt_row(r, paid, {}) for r in rows) if d["state"] != "paid"]


def debt_block(cid: int, lang: str, co: int = None) -> str:
    """«Общий долг» и по каждой покупке: сколько осталось (из скольких), срок."""
    t, ds = T[lang], open_debts(cid, co)
    if not ds:
        return ""
    lines = [t["debt_all"].format(sum=_money(sum(d["left"] for d in ds), lang))]
    for d in ds:
        lines.append(t["debt_row"].format(id=d["sale_id"], date=d["date"], left=_money(d["left"], lang), due=d["due"],
                                          of=t["debt_of"].format(amount=_money(d["amount"], lang)) if d["paid"] > 0.5 else "",
                                          late=t["late"] if d["state"] == "overdue" else ""))
    return "\n".join(lines)


def debt_text(cid: int, lang: str) -> str:
    return debt_block(cid, lang) or T[lang]["nodebt"]


def thanks_text(sid: int):
    """Текст «спасибо за покупку» и список (user_id, lang) тестового бота для этой продажи."""
    import shop
    with core.db() as c:
        s = c.execute("SELECT s.*, sc.name AS cname FROM shop_sales s LEFT JOIN shop_clients sc ON sc.id=s.client_id "
                      "WHERE s.id=?", (sid,)).fetchone()
        if not s or s["company_id"] != radi_co():  # тестовый бот — только продажи RADI
            return []
        users = [dict(r) for r in c.execute("SELECT * FROM erp_test_users WHERE client_id=?", (s["client_id"],))]
        b = c.execute("SELECT amount, unfreeze_at FROM shop_bonus WHERE sale_id=?", (sid,)).fetchone()
    res = []
    for u in users:
        lang = u["lang"] if u["lang"] in T else "uz"
        t = T[lang]
        extra = ""
        if s["loyalty_amount"]:
            extra += t["earned"].format(sum=_money(s["loyalty_amount"], lang))
        if s["points_spent"]:
            extra += t["spent"].format(sum=_money(s["points_spent"], lang))
        if b:
            extra += t["frz"].format(sum=_money(b["amount"], lang), date=_date(b["unfreeze_at"]))
        if s["debt_amount"]:
            extra += t["debt_new"].format(sum=_money(s["debt_amount"], lang), due=_date(s["debt_due"] or "")) + "\n"
        name = html.escape((s["cname"] or "").split(" ")[0]) or t["client"]
        res.append((u["user_id"], lang, t["thanks"].format(name=name, sum=_money(s["amount"] - (s["discount"] or 0), lang),
                                                            extra=extra, bal=_money(points(s["client_id"], s["company_id"]), lang))
                    + ("\n\n" + debt_block(s["client_id"], lang) if s["debt_amount"] else ""),
                    _url(s["rtoken"])))
    return res


# ---------- бот ----------

def _kb(lang):
    from telegram import KeyboardButton, ReplyKeyboardMarkup
    t = T[lang]
    from telegram import WebAppInfo
    return ReplyKeyboardMarkup([[KeyboardButton(t["app"], web_app=WebAppInfo(url=app_url()))],
                                [KeyboardButton(t["bonus"]), KeyboardButton(t["buys"])],
                                [KeyboardButton(t["debt"]), KeyboardButton(t["lang"])]], resize_keyboard=True)


def _hamyon_kb(lang):
    """Меню нового человека: только «👛 Hamyon» (номер спросит и проверит мини-приложение)."""
    from telegram import KeyboardButton, ReplyKeyboardMarkup, WebAppInfo
    return ReplyKeyboardMarkup([[KeyboardButton(T[lang]["app"], web_app=WebAppInfo(url=app_url()))]], resize_keyboard=True)


def _open_btn(lang):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
    return InlineKeyboardMarkup([[InlineKeyboardButton(T[lang]["open"], web_app=WebAppInfo(url=app_url()))]])


def _menu_once(uid: int) -> bool:
    """Меню после привязки — один раз (вход мог сделать и кабинет, раньше, чем бот получил карточку с номером)."""
    with core.db() as c:
        return c.execute("UPDATE erp_test_users SET menu_at=? WHERE user_id=? AND menu_at IS NULL",
                         (core.now().strftime(core.FMT), uid)).rowcount > 0


async def _start(update, context):
    """/start — сразу «👛 Hamyon» (в меню и кнопкой в сообщении): без выбора языка и кнопки номера."""
    m = update.effective_message
    uid = update.effective_user.id
    lang = _lang(uid)
    linked = await asyncio.to_thread(_user, uid)
    await m.reply_text(T[lang]["hello"], reply_markup=_kb(lang) if linked else _hamyon_kb(lang))
    await m.reply_text(T[lang]["wallet"], reply_markup=_open_btn(lang))
    if linked:
        await asyncio.to_thread(_menu_once, uid)


async def _ask_lang(update, context):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    await update.message.reply_text("Tilni tanlang / Выберите язык", reply_markup=InlineKeyboardMarkup(
        [[InlineKeyboardButton("🇺🇿 O'zbekcha", callback_data="tl:uz"), InlineKeyboardButton("🇷🇺 Русский", callback_data="tl:ru")]]))


async def _lang_cb(update, context):
    q = update.callback_query
    lang = q.data.split(":")[1] if q.data.split(":")[1] in T else "uz"
    await q.answer()
    if await asyncio.to_thread(set_lang, q.from_user.id, lang):
        await q.message.reply_text("✅", reply_markup=_kb(lang))
    else:  # старая кнопка выбора языка у непривязанного — сразу «👛 Hamyon»
        await _start(update, context)


async def _contact(update, context):
    """Номер из «👛 Hamyon» (Telegram сам шлёт карточку в чат): привязать по RADI ERP, карточку убрать, показать меню."""
    import radiauth
    m = update.message
    uid = m.from_user.id
    if m.contact.user_id != uid:  # чужая карточка
        await _start(update, context)
        return
    await asyncio.to_thread(radiauth.contact_seen, uid, m.contact.phone_number)
    ok = await asyncio.to_thread(radiauth.register, uid, m.contact.phone_number)
    try:
        await m.delete()
    except Exception as e:  # noqa: BLE001
        logging.warning("RADI Hamyon: карточка с номером не удалилась: %s", e)
    lang = _lang(uid)
    if not ok:
        await context.bot.send_message(uid, T[lang]["notfound"], reply_markup=_hamyon_kb(lang))
    elif await asyncio.to_thread(_menu_once, uid):
        with core.db() as c:
            r = c.execute("SELECT s.name FROM erp_test_users u JOIN shop_clients s ON s.id=u.client_id WHERE u.user_id=?", (uid,)).fetchone()
        name = html.escape((r["name"] if r else "") or "") or T[lang]["client"]
        await context.bot.send_message(uid, T[lang]["ok"].format(name=name), parse_mode="HTML", reply_markup=_kb(lang))
        await context.bot.send_message(uid, T[lang]["wallet"], reply_markup=_open_btn(lang))


async def _text(update, context):
    m = update.message
    uid = m.from_user.id
    t0 = time.perf_counter()
    u = await asyncio.to_thread(_user, uid)
    if not u:
        await _start(update, context)
        return
    lang = u["lang"] if u["lang"] in T else "uz"
    txt = (m.text or "").strip()
    fn = None
    for k, f in (("bonus", bonus_text), ("buys", buys_text), ("debt", debt_text)):
        if txt in (T["uz"][k], T["ru"][k]):
            fn = f
    if txt in (T["uz"]["lang"], T["ru"]["lang"]):
        await _ask_lang(update, context)
        return
    if not fn:
        await m.reply_text("👇", reply_markup=_kb(lang))
        return
    body = await asyncio.to_thread(fn, u["client_id"], lang)
    ms = int((time.perf_counter() - t0) * 1000)
    await m.reply_text(body + "\n\n" + T[lang]["speed"].format(ms=ms), parse_mode="HTML",
                       disable_web_page_preview=True, reply_markup=_kb(lang))


def _send_bg(msgs) -> None:
    """Отправить [(user_id, текст)] из потока кабинета в тестовый бот, не дожидаясь."""
    app, loop = _st["app"], _st["loop"]
    if not msgs or not app or not loop or loop.is_closed():
        return

    async def send():
        for uid, text in msgs:
            try:
                await app.bot.send_message(uid, text, parse_mode="HTML", disable_web_page_preview=True)
            except Exception as e:  # noqa: BLE001
                logging.warning("ERP тест-бот: не отправилось %s: %s", uid, e)
    asyncio.run_coroutine_threadsafe(send(), loop)


def repay_texts(cid: int, amount: float) -> list:
    """Сообщение клиенту о погашении долга: принято, сколько осталось и по каждой покупке (или «долг закрыт»)."""
    with core.db() as c:
        users = [dict(r) for r in c.execute("SELECT * FROM erp_test_users WHERE client_id=?", (cid,))]
    out = []
    for u in users:
        lang = u["lang"] if u["lang"] in T else "uz"
        t = T[lang]
        block = debt_block(cid, lang)
        out.append((u["user_id"], t["pay_ok"].format(sum=_money(amount, lang)) + "\n\n" + (block or t["pay_done"])))
    return out


def notify_repay(cid: int, amount: float, co: int = None) -> None:
    """Из erp_clients.repay: клиенту — оплата принята, остаток долга. Долг XUPING — в XUPING Bonus; RADI — в тестовый бот."""
    if co == XUPING_CO:
        t = lambda lang: T[lang]["pay_ok"].format(sum=_money(amount, lang)) + "\n\n" + (debt_block(cid, lang, XUPING_CO) or T[lang]["pay_done"])
        try:
            xp_send(cid, t)
        except Exception:  # noqa: BLE001 — погашение уже сохранено
            logging.exception("XUPING Bonus: сообщение о погашении")
        return
    if co is not None and co != radi_co():
        return
    try:
        _send_bg(repay_texts(cid, amount))
    except Exception:  # noqa: BLE001 — погашение уже сохранено
        logging.exception("ERP тест-бот: сообщение о погашении")


def debt_remind_texts(cid: int, rows: list, days: int) -> list:
    """Напоминание клиенту о долге: rows — [{sale_id, date, left, due}] с одинаковым сроком; days — сколько дней до срока (−5 — просрочка)."""
    with core.db() as c:
        users = [dict(r) for r in c.execute("SELECT * FROM erp_test_users WHERE client_id=?", (cid,))]
    out = []
    for u in users:
        lang = u["lang"] if u["lang"] in T else "uz"
        t = T[lang]
        out.append((u["user_id"], t["rem"][days] + "\n\n" + "\n".join(
            t["rem_row"].format(id=r["sale_id"], date=r["date"], left=_money(r["left"], lang), due=r["due"]) for r in rows)))
    return out


def notify_release(cid: int, amount: float, sale_id: int = None) -> None:
    """Из shop.unfreeze: замороженный бонус перешёл в баллы — клиенту в тестовый бот (только бонус компании RADI)."""
    with core.db() as c:
        if sale_id:
            s = c.execute("SELECT company_id FROM shop_sales WHERE id=?", (sale_id,)).fetchone()
            if s and s[0] != radi_co():
                return
        users = [dict(r) for r in c.execute("SELECT * FROM erp_test_users WHERE client_id=?", (cid,))]
    msgs = []
    for u in users:
        lang = u["lang"] if u["lang"] in T else "uz"
        msgs.append((u["user_id"], T[lang]["rel"].format(sum=_money(amount, lang), bal=_money(points(cid, radi_co()), lang))))
    if msgs:
        _send_bg(msgs)


def notify_sale(sid: int) -> None:
    """Из shop.create_sale (поток кабинета): сразу отправить «спасибо за покупку» в тестовый бот. Без ожидания."""
    app, loop = _st["app"], _st["loop"]
    if not app or not loop or loop.is_closed():
        return
    try:
        msgs = thanks_text(sid)
    except Exception:  # noqa: BLE001 — продажа уже сохранена, тест-бот не должен ей мешать
        logging.exception("ERP тест-бот: текст продажи")
        return

    async def send():
        for uid, lang, text, _url_ in msgs:  # без чека — только текст
            try:
                await app.bot.send_message(uid, text, parse_mode="HTML", disable_web_page_preview=True)
            except Exception as e:  # noqa: BLE001
                logging.warning("ERP тест-бот: не отправилось %s: %s", uid, e)
    asyncio.run_coroutine_threadsafe(send(), loop)


async def _setup(app):
    """Старую кнопку мини-приложения (от прежнего бота) — заменить на «Hamyon». Имя бота (сейчас «RADI Hamyon»)
    программа не трогает — его меняет только владелец в BotFather."""
    from telegram import MenuButtonWebApp, WebAppInfo
    try:
        await app.bot.set_chat_menu_button(menu_button=MenuButtonWebApp("Hamyon", WebAppInfo(url=app_url())))
    except Exception as e:  # noqa: BLE001
        logging.warning("ERP тест-бот: кнопка меню: %s", e)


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


def check_init(init_data: str, token: str = None):
    """Подпись Telegram от тестового бота (или от бота token) → id пользователя (или None)."""
    import hashlib
    import hmac
    from urllib.parse import parse_qsl
    token = TOKEN if token is None else token
    if not token or not init_data:
        return None
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received = pairs.pop("hash", None)
    if not received:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), received):
        return None
    if time.time() - int(pairs.get("auth_date", 0) or 0) > 86400:
        return None
    try:
        import json
        return int(json.loads(pairs.get("user") or "{}").get("id") or 0) or None
    except (ValueError, TypeError):
        return None


APP_LANGS = ("uz", "ru", "en")
TEST_BIRTH = "1999-01-10"  # у кого в ERP нет даты рождения — тестовая (решение владельца)


def check_any(init_data: str):
    """(uid, main): тестовый бот (подпись или «rd:<токен>» — «👛 Hamyon» RADI, radiauth.py) → (uid, False); XUPING Bonus у клиента «пробно из ERP» → (uid, True); иначе (None, False).
    «cl:<токен>» — XUPING Bonus, открыт кнопкой «👛 Hamyon» нижнего меню (вход по номеру, clientauth.py)."""
    import clientauth
    import radiauth
    if str(init_data or "").startswith(radiauth.PREFIX):
        uid = radiauth.session_user(init_data)
        return (uid, False) if uid else (None, False)
    if str(init_data or "").startswith(clientauth.PREFIX):
        uid = clientauth.session_user(init_data)
        return (uid, True) if uid and trial_client(uid) else (None, False)
    uid = check_init(init_data)
    if uid:
        return uid, False
    uid = check_init(init_data, getattr(config, "CLIENT_BOT_TOKEN", "") or "")
    if uid and trial_client(uid):
        return uid, True
    return None, False


def set_lang(uid: int, lang: str, main: bool = False) -> bool:
    if lang not in APP_LANGS:
        return False
    with core.db() as c:
        if main:  # XUPING Bonus — язык клиента бота
            return c.execute("UPDATE clients SET lang=? WHERE user_id=?", (lang, uid)).rowcount > 0
        return c.execute("UPDATE erp_test_users SET lang=? WHERE user_id=?", (lang, uid)).rowcount > 0


def me_data(uid: int, main: bool = False) -> dict:
    """Всё для мини-приложения одним запросом — только из базы RADI ERP.
    Тестовый бот — компания RADI (без статусов); main — XUPING Bonus «пробно из ERP», компания XUPING (со статусом)."""
    import erp_clients
    t0 = time.perf_counter()
    if main:
        cid = trial_client(uid)
        cl0 = core.get_client(uid) or {}
        u = {"client_id": cid, "lang": cl0.get("lang") or "uz", "phone": cl0.get("phone") or ""} if cid else None
        co = XUPING_CO
    else:
        u, co = _user(uid), radi_co()
    if not u:
        return {"linked": False, "lang": "uz", "slides": _slides()}
    cid = u["client_id"]
    month = core.now().strftime("%Y-%m")
    try:  # вышел из Plus — неиспользованные обмены Plus отменяются (до того, как читать покупки)
        import exchanges
        exchanges.init()
        with core.db() as c:
            exchanges.plus_sync(c, cid, co)
    except Exception:  # noqa: BLE001
        logging.exception("обмен Plus: проверка статуса")
    with core.db() as c:
        cl = c.execute("SELECT * FROM shop_clients WHERE id=?", (cid,)).fetchone()
        rows = [dict(r) for r in c.execute("SELECT s.*, p.title AS point FROM shop_sales s LEFT JOIN shop_points p ON p.id=s.point_id "
                                           "WHERE client_id=? AND status IN ('ok', 'return') AND s.company_id=? ORDER BY s.id DESC", (cid, co))]
        items = {}
        if rows:
            for r in c.execute("SELECT * FROM shop_sale_items WHERE sale_id IN (%s)" % ",".join(str(r["id"]) for r in rows[:50])):
                items.setdefault(r["sale_id"], []).append({"name": r["name"], "qty": r["qty"], "price": r["price"]})
        paid = erp_clients._paid_map(c)
        loy = [dict(r) for r in c.execute("SELECT l.* FROM shop_loyalty l WHERE l.client_id=? AND COALESCE(l.company_id, 1)=? "
                                          "ORDER BY l.id DESC LIMIT 100", (cid, co))]
        pays = [dict(r) for r in c.execute("SELECT p.* FROM shop_debt_pays p JOIN shop_sales s ON s.id=p.sale_id WHERE p.client_id=? "
                                           "AND s.company_id=? ORDER BY p.id DESC", (cid, co))]
        inst = [dict(r) for r in c.execute(  # рассрочки: покупки, оплаченные типом «❄︎ Рассрочка» (Uzum Nasiya, Iman, Variant, Anor Bank)
            "SELECT s.id, s.created_at, s.contract, sp.amount, t.title, b.amount AS bonus, b.unfreeze_at, b.status AS bst, "
            "COALESCE(s.exch_total, 0) AS ext, COALESCE(s.exch_used, 0) AS exu, COALESCE(s.bonus_got, 0) AS bgot, s.nav_mode "
            "FROM shop_sale_pay sp JOIN shop_sales s ON s.id=sp.sale_id JOIN shop_pay_types t ON t.id=sp.pay_type_id "
            "LEFT JOIN shop_bonus b ON b.sale_id=s.id WHERE s.client_id=? AND s.status='ok' AND t.kind='nasiya' AND s.company_id=? "
            "ORDER BY s.id DESC", (cid, co))]
        import agreements
        agr = agreements.accepted(c, [x["id"] for x in inst])
    import exchanges
    net = lambda r: (r["amount"] - (r["discount"] or 0)) * (-1 if r["status"] == "return" else 1)
    fb = frozen(cid, co)
    debts = [erp_clients._debt_row(r, paid, {}) for r in rows if r["status"] == "ok" and (r["debt_amount"] or 0) > 0]
    debts = [d for d in debts if d["state"] != "paid"]
    birth = (cl["birth"] if cl and "birth" in cl.keys() else "") or TEST_BIRTH
    res = {"linked": True, "lang": u["lang"] if u["lang"] in APP_LANGS else "uz", "name": (cl["name"] if cl else "") or "",
           "birth": _date(birth)[:5], "slides": _slides(),
           "phone": u["phone"] or "", "points": points(cid, co), "main": main,
           "frozen": sum(b["amount"] for b in fb), "frozen_until": _date(fb[0]["unfreeze_at"]) if fb else "",
           "total": sum(net(r) for r in rows), "count": sum(1 for r in rows if r["status"] == "ok"),
           "month": sum(net(r) for r in rows if r["created_at"][:7] == month),
           "month_count": sum(1 for r in rows if r["status"] == "ok" and r["created_at"][:7] == month),
           # главная XUPING: аналитика покупок — суммы и количество за последние 6 месяцев (текущий — последний)
           "months": _months6(rows, month, net),
           "sales": [{"id": r["id"], "date": _date(r["created_at"]), "time": r["created_at"][11:16], "sum": net(r),
                      "ret": r["status"] == "return", "point": r.get("point") or "", "loyalty": r["loyalty_amount"] or 0,
                      "items": items.get(r["id"], []), "url": _url(r["rtoken"]),
                      # обмен Plus на эту покупку (1 раз, 30 дней, в день обмена по QR)
                      "x": {"s": r["id"], "xt": r.get("exch_total") or 0,
                            "xl": 0 if exchanges.expired(r["created_at"]) else max(0, (r.get("exch_total") or 0) - (r.get("exch_used") or 0)),
                            "xe": bool((r.get("exch_total") or 0) > (r.get("exch_used") or 0) and exchanges.expired(r["created_at"])),
                            "xu": _date(str(exchanges.till(r["created_at"]) or ""))} if r.get("exch_plus") == 1 else None} for r in rows[:50]],
           "debts": [{"sale_id": d["sale_id"], "left": d["left"], "amount": d["amount"], "paid": d["paid"], "due": d["due"],
                      "date": d["date"], "overdue": d["state"] == "overdue"} for d in debts],
           "debt": round(sum(d["left"] for d in debts), 2),
           "loy": [{"d": _date(x["created_at"]), "t": (x["created_at"] or "")[11:16], "a": x["amount"], "k": x["kind"], "s": x["sale_id"]}
                   for x in loy if abs(x["amount"] or 0) > 0.5],
           "frz": [{"s": b["sale_id"], "a": b["amount"], "u": _date(b["unfreeze_at"]),
                    "c": next((r.get("contract") or "" for r in rows if r["id"] == b["sale_id"]), ""),
                    "d": next((_date(r["created_at"]) for r in rows if r["id"] == b["sale_id"]), "")} for b in fb],
           "inst": [{"s": x["id"], "d": _date(x["created_at"]), "c": x.get("contract") or "", "a": x["amount"], "p": x["title"] or "",
                     "b": x["bonus"] or 0, "u": _date(x["unfreeze_at"]) if x["unfreeze_at"] else "", "fz": x["bst"] == "frozen",
                     "got": x["bst"] == "given" or (bool(x["bgot"]) and x["bst"] != "released"), "rel": x["bst"] == "released",
                     "xt": x["ext"], "xl": 0 if exchanges.expired(x["created_at"]) else max(0, x["ext"] - x["exu"]),
                     "xe": bool(x["ext"] > x["exu"] and exchanges.expired(x["created_at"])),
                     "xu": _date(str(exchanges.till(x["created_at"]) or "")),
                     "ag": bool(agr.get(x["id"])), "nv": exchanges.nav_on(x["nav_mode"])} for x in inst if x["bst"] != "cancelled" or x["ext"]],
           "dhist": sorted([{"k": "buy", "s": r["id"], "a": r["debt_amount"], "at": r["created_at"]} for r in rows
                            if r["status"] == "ok" and (r["debt_amount"] or 0) > 0]
                           + [{"k": "pay", "s": x["sale_id"], "a": x["amount"], "at": x["created_at"], "i": x["id"]} for x in pays],
                           key=lambda e: (e["at"] or "", e["k"] == "pay", e.get("i", 0)), reverse=True)}
    for e in res["dhist"]:
        e.pop("i", None)
        e["d"], e["t"] = _date(e["at"]), (e.pop("at") or "")[11:16]
    if cl and main:  # статус Bronza / Plus / Silver — только XUPING (в RADI статусов пока нет)
        with core.db() as c:
            tk = erp_clients._tier_of(cl, *erp_clients._tier_maps(c))
        res["tier"] = erp_clients.tier_info(tk)
        if tk == "bronza" and getattr(config, "SILVER_UPGRADE_URL", ""):  # «🥈 Стать Silver» — как в старом кабинете XUPING Bonus
            soon = bool(getattr(config, "SILVER_UPGRADE_SOON", False)) and not erp_clients.silver_offer(cid)  # выключатель в карточке
            res["upgrade"] = "" if soon else config.SILVER_UPGRADE_URL
            res["upgrade_soon"] = soon
        if tk in ("bronza", "plus") and getattr(config, "SILVER_UPGRADE_URL", ""):  # вкладка статуса: «🚀 Statusni oshirish» под таблицей — всегда работает
            res["up_url"] = config.SILVER_UPGRADE_URL
    if cl and main:  # «💰 Кэшбэк N%»: личный % клиента в XUPING (shop_client_co.loyalty_pct), пусто — общий из настроек ERP
        try:
            import shop
            with core.db() as c:
                pct = shop.client_pct(c, cid, co)  # свой % → Plus 30% → общий
            if pct is None:
                pct = shop.settings().get("loyalty_pct")
            res["cashback"] = round(float(pct), 1) if pct is not None and float(pct) > 0 else 0
        except Exception:
            logging.exception("XUPING Bonus: кэшбэк %s", cid)
    mid = cl["manager_id"] if cl and "manager_id" in cl.keys() else None
    if mid and (core.employee(mid) or core.is_admin(mid)):  # «👤 Ваш менеджер» — из RADI ERP (карточка клиента)
        import managers
        ct = managers.contact(mid)
        res["manager"] = {"name": ct["name"], "role": (core.employee(mid) or {}).get("role") or "",
                          "url": ct.get("url") or (f"https://t.me/{ct['username']}" if ct["username"] else f"tg://user?id={mid}")}
    try:  # «🔁 Обмен» по договору — QR в пятницу (exchanges.py)
        import exchanges
        res["exch"] = exchanges.client_state(cid, co)
    except Exception:  # noqa: BLE001
        logging.exception("обмен: состояние клиента")
    res["ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return res


def exch_burn(uid: int, main: bool = False, sale_id=None):
    """Клиент подтвердил «использовать обмен» → (ok, msg_key, state)."""
    import exchanges
    if main:
        cid, co = trial_client(uid), XUPING_CO
    else:
        u = _user(uid)
        cid, co = (u["client_id"] if u else None), radi_co()
    if not cid:
        return False, "none", None
    return exchanges.burn(cid, co, sale_id)


def agreement(uid: int, main: bool, sale_id, lang: str = "uz", accept: bool = False):
    """«📝 Доп. соглашение» к договору рассрочки: текст (accept=False) или согласие клиента (accept=True)."""
    import agreements
    if main:
        cid = trial_client(uid)
    else:
        u = _user(uid)
        cid = u["client_id"] if u else None
    if not cid or not sale_id:
        return None
    if accept:
        agreements.accept(int(cid), int(sale_id), lang, uid)
    return agreements.get(int(cid), int(sale_id), lang)


def _slides() -> list:
    try:
        import erp_slides
        return erp_slides.slides(active_only=True)
    except Exception:  # noqa: BLE001
        return []

# Кабинет клиента: светлая «девичья» тема RADI jewelry в стиле iOS (стекло, мягкие тени, тонкие линейные иконки).
PAGE = r"""<!doctype html><html lang="uz"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<title>RADI jewelry</title><script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--pink:#ef7fb0;--pink2:#f6a8c9;--rose:#e2689c;--ink:#1d1d1f;--sub:#8e8e93;--line:rgba(60,60,67,.12);
 --glass:rgba(255,255,255,.72);--shadow:0 10px 30px rgba(226,104,156,.12),0 1px 2px rgba(0,0,0,.04)}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;background:#fbf6f8;color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"SF Pro Display","SF Pro Text","Helvetica Neue",Inter,Roboto,sans-serif;
 -webkit-font-smoothing:antialiased;letter-spacing:-.01em}
body{background:radial-gradient(120% 60% at 100% 0%,#ffe1ee 0%,rgba(255,225,238,0) 60%),radial-gradient(90% 50% at 0% 30%,#fff0f6 0%,rgba(255,240,246,0) 70%),#fbf6f8;min-height:100vh}
.w{max-width:520px;margin:0 auto;padding:18px 16px calc(40px + env(safe-area-inset-bottom))}
.fade{animation:up .55s cubic-bezier(.2,.8,.2,1) both}@keyframes up{from{opacity:0;transform:translateY(12px)}to{opacity:1;transform:none}}
.hdr{display:flex;gap:16px;align-items:center;margin:4px 2px 18px}
.ava{width:104px;height:104px;border-radius:50%;flex:none;padding:4px;background:conic-gradient(from 200deg,#f9c5da,#ef7fb0,#fbd9e7,#e2689c,#f9c5da);
 box-shadow:0 12px 30px rgba(226,104,156,.28)}
.ava img{width:100%;height:100%;border-radius:50%;object-fit:cover;border:3px solid #fff;background:#fff}
.hi{color:var(--rose);font-size:14px;font-weight:600}.nm{font-size:25px;font-weight:700;line-height:1.12;margin:3px 0 4px;letter-spacing:-.02em}
.ph{color:var(--sub);font-size:14.5px}.bd{display:inline-flex;align-items:center;gap:6px;margin-top:6px;font-size:13.5px;color:#6e6e73}
.seg{display:flex;background:rgba(118,118,128,.12);border-radius:10px;padding:2px;margin-top:10px;width:max-content}
.seg button{border:0;background:none;font:600 13px inherit;font-family:inherit;color:var(--ink);padding:6px 14px;border-radius:8px;transition:.25s}
.seg button.on{background:#fff;box-shadow:0 3px 8px rgba(0,0,0,.12),0 0 0 .5px rgba(0,0,0,.04)}
.sl{position:relative;margin:0 -16px 6px}.track{display:flex;overflow-x:auto;scroll-snap-type:x mandatory;scrollbar-width:none;padding:2px 16px;gap:12px}
.track::-webkit-scrollbar{display:none}
.slide{flex:0 0 100%;scroll-snap-align:center;aspect-ratio:16/9;border-radius:22px;overflow:hidden;box-shadow:var(--shadow);background:#fff;position:relative}
.slide img{width:100%;height:100%;object-fit:cover;display:block}
.ph-slide{display:flex;flex-direction:column;justify-content:flex-end;padding:20px;color:#fff;
 background:linear-gradient(135deg,#f9b8d3 0%,#ef7fb0 55%,#d9578f 100%)}
.ph-slide b{font-size:22px;letter-spacing:-.02em}.ph-slide span{opacity:.9;font-size:13.5px;margin-top:4px}
.ph-slide i{position:absolute;right:-30px;top:-30px;width:160px;height:160px;border-radius:50%;background:rgba(255,255,255,.18)}
.dots{display:flex;justify-content:center;gap:6px;margin:10px 0 14px}.dots i{width:6px;height:6px;border-radius:3px;background:rgba(60,60,67,.18);transition:.3s}
.dots i.on{width:18px;background:var(--pink)}
.g2{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:12px}
.card{background:var(--glass);-webkit-backdrop-filter:saturate(180%) blur(20px);backdrop-filter:saturate(180%) blur(20px);
 border:.5px solid rgba(255,255,255,.9);border-radius:22px;box-shadow:var(--shadow);padding:16px}
.ic{width:36px;height:36px;border-radius:11px;display:grid;place-items:center;background:linear-gradient(135deg,#ffe3ef,#ffd0e3);color:var(--rose)}
.ic svg{width:20px;height:20px}.cap{font-size:12px;font-weight:600;color:var(--sub);text-transform:uppercase;letter-spacing:.04em;margin-top:12px}
.num{font-size:22px;font-weight:700;letter-spacing:-.02em;margin-top:2px}.num small{font-size:13px;font-weight:600;color:var(--sub)}
.mini{font-size:12.5px;color:var(--sub);margin-top:2px}
.bonus{position:relative;overflow:hidden;color:#fff;border:0;background:linear-gradient(135deg,#f7a6c8 0%,#ec77aa 50%,#d6588e 100%);
 box-shadow:0 18px 40px rgba(226,104,156,.35);padding:20px;margin-bottom:12px}
.bonus:before{content:"";position:absolute;right:-40px;top:-50px;width:190px;height:190px;border-radius:50%;background:rgba(255,255,255,.16)}
.bonus:after{content:"";position:absolute;left:-30px;bottom:-70px;width:160px;height:160px;border-radius:50%;background:rgba(255,255,255,.10)}
.bonus .ic{background:rgba(255,255,255,.25);color:#fff}.bonus .cap{color:rgba(255,255,255,.85)}
.bonus .num{font-size:38px}.bonus .num small{color:rgba(255,255,255,.85);font-size:16px}.bonus .mini{color:rgba(255,255,255,.9)}
.sec{font-size:20px;font-weight:700;letter-spacing:-.02em;margin:22px 4px 10px;display:flex;justify-content:space-between;align-items:baseline}
.sec span{font-size:14px;font-weight:600;color:var(--rose)}
.list{padding:0 0 0 16px;overflow:hidden}.row{display:flex;gap:12px;align-items:center;padding:13px 16px 13px 0;border-bottom:.5px solid var(--line);cursor:pointer}
.row:last-child{border-bottom:0}.row:active{opacity:.6}.rt{flex:1;min-width:0}.rt b{display:block;font-size:15.5px;font-weight:600}
.rt div{font-size:13px;color:var(--sub);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.am{font-weight:600;font-size:15.5px;text-align:right;white-space:nowrap}.am div{font-size:12px;color:#34c759;font-weight:600}
.chev{color:#c7c7cc;font-size:20px;margin-left:2px}.neg{color:#ff3b30}
.debt{border:.5px solid rgba(255,59,48,.18)}
.dl{margin-top:10px;border-top:.5px solid rgba(60,60,67,.12)}.dr{position:relative;display:flex;justify-content:space-between;gap:10px;padding:11px 0 13px;border-bottom:.5px solid rgba(60,60,67,.1)}
.dr:last-child{border-bottom:0}.dt b{display:block;font-size:15px;color:#1c1c1e}.dt span,.da span{font-size:12.5px;color:#8e8e93}
.da{text-align:right}.da b{display:block;font-size:17px;color:#ff3b30}.dr.late .dt span{color:#ff3b30}
.dr i{position:absolute;left:0;bottom:4px;height:3px;border-radius:2px;background:#34c759}.debt .ic{background:#ffe5e3;color:#ff3b30}.debt .num{color:#ff3b30}
.tap{cursor:pointer}.tap:active{transform:scale(.985)}.more{display:flex;justify-content:space-between;align-items:center;margin-top:12px;font-size:14px;font-weight:600}
.bonus .more{color:#fff}.debt .more{color:#ff3b30;border-top:.5px solid rgba(60,60,67,.12);padding-top:12px}
.back{border:0;background:none;color:var(--rose);font:600 16px inherit;font-family:inherit;padding:4px 0 10px;cursor:pointer}
.pg{font-size:30px;font-weight:700;letter-spacing:-.03em;margin:0 4px 14px}.dh{font-size:13px;font-weight:600;color:var(--sub);text-transform:uppercase;letter-spacing:.04em;margin:18px 4px 8px}
.pos{color:#34c759}
.tier{display:inline-block;margin:4px 0 2px;padding:4px 12px;border-radius:99px;font-size:13px;font-weight:700;letter-spacing:.02em}
.tier.t-bronza{background:linear-gradient(135deg,#f3d2b3,#e0a77a);color:#6b3e1c}.tier.t-silver{background:linear-gradient(135deg,#f1f3f6,#c9ced6);color:#4a4f58}
.tier.t-gold{background:linear-gradient(135deg,#fff1c2,#e8bf55);color:#6a4c00}.tier.t-plus{background:linear-gradient(135deg,#fbe3c8,#d9a676);color:#5a2f12}
.mgr{display:flex;align-items:center;gap:14px;margin-bottom:12px}.mgr .av{width:52px;height:52px;border-radius:50%;flex:none;display:grid;place-items:center;
 font-size:22px;font-weight:700;color:#fff;background:linear-gradient(135deg,#f7a6c8,#d6588e);box-shadow:0 8px 20px rgba(214,88,142,.3)}
.mgr .mt{flex:1;min-width:0}.mgr .mt b{display:block;font-size:17px}.mgr .mt span{font-size:13px;color:var(--sub)}
.mgr button{border:0;border-radius:14px;padding:10px 14px;font:600 14px inherit;font-family:inherit;color:#fff;background:var(--pink);cursor:pointer}
.dcard{background:linear-gradient(135deg,#ffb4a8 0%,#ff7a6b 50%,#e8505b 100%);box-shadow:0 18px 40px rgba(232,80,91,.3)}
.icard{background:linear-gradient(135deg,#c9b6ff 0%,#9d7bf5 50%,#7a55e0 100%);box-shadow:0 18px 40px rgba(122,85,224,.3)}
.dcard .num,.icard .num{font-size:34px}.tag{display:inline-block;font-size:12px;font-weight:600;padding:3px 8px;border-radius:8px;background:rgba(122,85,224,.1);color:#6a47d1;margin-top:4px}.frzc{background:linear-gradient(135deg,#bfe3ff 0%,#7fbef5 55%,#4f97e0 100%);box-shadow:0 18px 40px rgba(79,151,224,.3)}
.ms{text-align:center;color:var(--sub);font-size:12px;margin-top:22px}.ms b{color:#34c759;font-weight:600}
.e{text-align:center;color:var(--sub);padding:60px 20px;line-height:1.6;font-size:15px}
.load{display:grid;place-items:center;height:70vh}.load img{width:120px;height:120px;border-radius:50%;animation:pulse 1.4s ease-in-out infinite;box-shadow:var(--shadow)}
@keyframes pulse{50%{transform:scale(.94);opacity:.7}}
@font-face { font-family: "XF"; font-style: normal; font-display: swap; font-weight: 100 900; src: url(/static/fonts/inter-cyrillic-ext-opsz-normal.woff2) format("woff2-variations"), url(/static/fonts/inter-cyrillic-ext-opsz-normal.woff2) format("woff2"); unicode-range: U+0460-052F,U+1C80-1C8A,U+20B4,U+2DE0-2DFF,U+A640-A69F,U+FE2E-FE2F; }
@font-face { font-family: "XF"; font-style: normal; font-display: swap; font-weight: 100 900; src: url(/static/fonts/inter-cyrillic-opsz-normal.woff2) format("woff2-variations"), url(/static/fonts/inter-cyrillic-opsz-normal.woff2) format("woff2"); unicode-range: U+0301,U+0400-045F,U+0490-0491,U+04B0-04B1,U+2116; }
@font-face { font-family: "XF"; font-style: normal; font-display: swap; font-weight: 100 900; src: url(/static/fonts/inter-latin-ext-opsz-normal.woff2) format("woff2-variations"), url(/static/fonts/inter-latin-ext-opsz-normal.woff2) format("woff2"); unicode-range: U+0100-02BA,U+02BD-02C5,U+02C7-02CC,U+02CE-02D7,U+02DD-02FF,U+0304,U+0308,U+0329,U+1D00-1DBF,U+1E00-1E9F,U+1EF2-1EFF,U+2020,U+20A0-20AB,U+20AD-20C0,U+2113,U+2C60-2C7F,U+A720-A7FF; }
@font-face { font-family: "XF"; font-style: normal; font-display: swap; font-weight: 100 900; src: url(/static/fonts/inter-latin-opsz-normal.woff2) format("woff2-variations"), url(/static/fonts/inter-latin-opsz-normal.woff2) format("woff2"); unicode-range: U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD; }
/* XUPING Bonus (пробно из ERP): дизайн как в кабинете XUPING Bonus — чёрный + фиолетовое свечение, стеклянные карточки, Inter.
   Розовый — только тестовый бот RADI. */
html.xp{--ink:#f5f3ff;--sub:#a39dc6;--line:rgba(168,140,255,.16);--shadow:inset 0 1px 0 rgba(255,255,255,.07),0 12px 30px rgba(0,0,0,.35);
 --glass:linear-gradient(160deg,rgba(44,33,82,.66),rgba(13,10,26,.82));--icon:linear-gradient(150deg,#b9a2ff 0%,#8b5cf6 45%,#5b21b6 100%);--acc:#c4b5fd}
html.xp,html.xp body{background:#06050c;color:#f5f3ff;font-family:"XF",Inter,-apple-system,BlinkMacSystemFont,"Helvetica Neue",Roboto,sans-serif;
 font-optical-sizing:auto;letter-spacing:-.011em}
html.xp body{background:#06050c;min-height:100vh}
html.xp body:before{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;
 background:radial-gradient(460px 320px at 105% -4%,rgba(124,58,237,.42),transparent 70%),radial-gradient(420px 360px at -10% 104%,rgba(91,33,182,.32),transparent 70%)}
html.xp .card{background:var(--glass);border:1px solid var(--line);border-radius:24px;box-shadow:var(--shadow);
 -webkit-backdrop-filter:blur(14px);backdrop-filter:blur(14px)}
html.xp .ic{background:var(--icon);color:#fff;border-radius:14px;width:40px;height:40px;
 box-shadow:inset 0 1px 0 rgba(255,255,255,.4),inset 0 -6px 12px rgba(46,16,101,.5),0 6px 18px rgba(124,58,237,.42)}
html.xp .cap{color:var(--sub);font-weight:550;letter-spacing:.06em}
html.xp .num{font-weight:650;font-variant-numeric:tabular-nums}html.xp .num small{color:var(--sub);font-weight:500}
html.xp .mini{color:var(--sub)}
/* шапка: фото в кольце статуса */
html.xp .hdr .ava{width:112px;height:112px;padding:4px;position:relative;box-shadow:none;background:linear-gradient(135deg,#a78bfa,#5b21b6)}
html.xp .hdr .ava.bronza{background:linear-gradient(135deg,#f0b27a,#8a4f24);box-shadow:0 0 22px rgba(205,127,50,.45)}
html.xp .hdr .ava.silver{background:linear-gradient(135deg,#f4f6fa,#8e98a8);box-shadow:0 0 22px rgba(200,210,225,.45)}
html.xp .hdr .ava.gold{background:linear-gradient(135deg,#ffe680,#c58a10);box-shadow:0 0 24px rgba(255,200,60,.55)}
html.xp .hdr .ava.plus{background:linear-gradient(135deg,#fbe3c8,#b9835a);box-shadow:0 0 22px rgba(226,180,138,.5)}
html.xp .hdr .ava img,html.xp .hdr .ava .ini{width:100%;height:100%;border-radius:50%;object-fit:cover;border:3px solid #06050c;background:#1a1530}
html.xp .hdr .ava .ini{display:grid;place-items:center;font-size:38px;font-weight:700;color:#fff;background:transparent}
html.xp .tb{position:absolute;right:-2px;bottom:-2px;width:36px;height:36px;border-radius:50%;border:3px solid #06050c;background:#1a1530;
 display:grid;place-items:center;font-size:17px}
html.xp .hi{color:var(--sub);font-weight:500}html.xp .nm{font-weight:700}
html.xp .ph{color:var(--sub)}html.xp .bd{color:var(--sub)}html.xp .bd svg{stroke:var(--acc)}
html.xp .tier{display:inline-flex;gap:6px;padding:5px 14px;font-size:14px;font-weight:700;color:#1a1306;margin:6px 0 4px}
html.xp .xcb{display:inline-flex;align-items:center;gap:5px;padding:4px 10px;border-radius:999px;vertical-align:middle;
 background:linear-gradient(135deg,rgba(255,214,120,.28),rgba(255,170,60,.18));border:1px solid rgba(255,214,120,.6);
 color:#ffe2a0;font-size:13px;font-weight:800;letter-spacing:.02em;text-transform:none}
html.xp .xtrow{display:flex;flex-wrap:nowrap;align-items:center;gap:6px;margin:6px 0 4px}html.xp .xtrow .tier{margin:0;padding:5px 11px}html.xp .xtrow .xcb{white-space:nowrap;padding:4px 9px;font-size:12.5px}
html.xp .tier.t-bronza{background:linear-gradient(90deg,#f0b27a,#b26a32);color:#1a1306}
html.xp .tier.t-silver{background:linear-gradient(90deg,#fff,#a9b3c2);color:#1a1306}
html.xp .tier.t-gold{background:linear-gradient(90deg,#fff0a8,#e0a21c);color:#1a1306}
html.xp .tier.t-plus{background:linear-gradient(90deg,#fbe3c8,#d9a676);color:#3a1d08}
html.xp .seg{background:rgba(255,255,255,.04);border:1px solid var(--line);border-radius:14px;padding:3px}
html.xp .seg button{color:#f5f3ff;font-weight:600;border-radius:10px}
html.xp .seg button.on{background:linear-gradient(135deg,#8b5cf6,#6d28d9);color:#fff;box-shadow:0 4px 14px rgba(124,58,237,.4)}
html.xp .w{padding-bottom:calc(96px + env(safe-area-inset-bottom))}
html.xp .xnav{position:fixed;left:0;right:0;bottom:0;z-index:50;display:flex;padding:8px 8px calc(8px + env(safe-area-inset-bottom));
 background:rgba(10,8,20,.92);-webkit-backdrop-filter:blur(18px);backdrop-filter:blur(18px);border-top:1px solid var(--line)}
html.xp .xnav button{flex:1;border:0;background:none;color:var(--sub);display:flex;flex-direction:column;align-items:center;gap:3px;font:inherit;font-size:11.5px;font-weight:600;padding:4px 0;cursor:pointer}
html.xp .xnav i{height:26px;display:grid;place-items:center}html.xp .xnav svg{width:24px;height:24px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linejoin:round;stroke-linecap:round}
html.xp .xnav .xe{font-size:21px;line-height:1;filter:grayscale(.5);opacity:.75}
html.xp .xnav button.on{color:#c4b5fd}html.xp .xnav button.on svg{filter:drop-shadow(0 0 6px rgba(167,139,250,.8))}html.xp .xnav button.on .xe{filter:none;opacity:1}
html.xp .tier[data-goxt]{cursor:pointer}
html.xp .xhero{position:relative;text-align:center;padding:26px 16px 22px;margin:4px 0 14px;border-radius:24px;border:1px solid var(--line);background:linear-gradient(160deg,#1a1530,#0d0a1a);box-shadow:var(--shadow)}
html.xp .xhero.t-silver{border-color:rgba(226,232,240,.55);box-shadow:0 0 34px rgba(226,232,240,.12),var(--shadow)}
html.xp .xhero.t-gold{border-color:rgba(234,179,8,.6);box-shadow:0 0 34px rgba(234,179,8,.16),var(--shadow)}
html.xp .xhero.t-plus{border-color:rgba(226,180,138,.6);box-shadow:0 0 34px rgba(226,180,138,.16),var(--shadow)}
html.xp .xhero.t-bronza{border-color:rgba(240,178,122,.5)}
html.xp .xhe{font-size:62px;line-height:1.1}html.xp .xhn{font-size:28px;font-weight:800;margin-top:4px}html.xp .xhs{color:var(--sub);font-size:14px;margin:2px 0 10px}
html.xp .xhero .xcb{display:inline-block}
/* вкладка статуса: карта статуса в стиле Apple Card — металл по статусу, крупный шрифт, без эмодзи */
html.xp .xscard{position:relative;overflow:hidden;aspect-ratio:1.586;margin:6px 0 18px;padding:20px 22px;border-radius:22px;display:flex;flex-direction:column;justify-content:space-between;
 color:#1d1d1f;background:linear-gradient(135deg,#fafbfc,#d9dde3 45%,#aeb5bf);box-shadow:inset 0 1px 0 rgba(255,255,255,.75),inset 0 0 0 .5px rgba(255,255,255,.5),0 18px 40px rgba(0,0,0,.5),0 2px 6px rgba(0,0,0,.35)}
html.xp .xscard:before{content:"";position:absolute;inset:0;background:radial-gradient(120% 80% at 10% 0%,rgba(255,255,255,.55),transparent 55%);pointer-events:none}
html.xp .xscard .xsh{position:absolute;top:0;bottom:0;left:0;width:45%;background:linear-gradient(100deg,transparent,rgba(255,255,255,.45),transparent);animation:xShine 5s ease-in-out infinite;pointer-events:none}
html.xp .xscard.t-bronza{color:#2a1408;background:linear-gradient(135deg,#f3c9a4,#c9895a 45%,#8a4d26)}
html.xp .xscard.t-plus{color:#3a2210;background:linear-gradient(135deg,#fbefe1,#e6c6a2 45%,#b98a5f)}
html.xp .xscard.t-silver{color:#1d1f24;background:linear-gradient(135deg,#ffffff,#dfe3e8 45%,#a9b1bc)}
html.xp .xscard.t-gold{color:#3a2a05;background:linear-gradient(135deg,#fff4cf,#e9c66b 45%,#b58a1e)}
html.xp .xc-top,html.xp .xc-bot{position:relative;z-index:1}
html.xp .xc-top{display:flex;justify-content:space-between;align-items:center}
html.xp .xc-brand{font-size:13px;font-weight:600;letter-spacing:.32em;opacity:.75}
html.xp .xc-cb{font-size:12.5px;font-weight:600;padding:5px 11px;border-radius:999px;background:rgba(255,255,255,.35);
 -webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px);box-shadow:inset 0 0 0 .5px rgba(255,255,255,.6)}
html.xp .xc-cap{font-size:13px;font-weight:500;opacity:.62;letter-spacing:-.01em}
html.xp .xc-name{font-size:40px;font-weight:700;letter-spacing:-.035em;line-height:1.05;margin-top:2px}
html.xp .xtier{margin-bottom:10px}html.xp .xtier.cur{border:1.5px solid rgba(196,181,253,.7);box-shadow:0 0 26px rgba(139,92,246,.22),var(--shadow)}
html.xp .xth{display:flex;justify-content:space-between;align-items:center;font-size:17px;margin-bottom:6px}
html.xp .xtag{font-size:11.5px;font-weight:800;padding:4px 10px;border-radius:99px;background:linear-gradient(135deg,#8b5cf6,#6d28d9);color:#fff}
html.xp .xtp{font-size:14px;padding:4px 0;color:#ddd6fe}
html.xp .xlock{text-align:center;padding:40px 20px;margin-top:10px}html.xp .xle{font-size:58px;margin-bottom:10px}html.xp .xlock b{font-size:20px}
html.xp .xls{display:inline-block;margin:10px 0;padding:6px 14px;border-radius:99px;background:rgba(255,255,255,.07);font-weight:700;font-size:14px}
html.xp .xlk{opacity:.75;cursor:default}html.xp .fi.xin{background:linear-gradient(135deg,#34d399,#059669)}html.xp .xcmp{position:relative;padding:10px 8px 8px;border:1px solid rgba(214,182,128,.35);background:linear-gradient(180deg,rgba(30,26,46,.9),rgba(14,12,24,.95));overflow:hidden}
html.xp .xcmp:before,html.xp .xcmp:after{content:"";position:absolute;left:12%;right:12%;height:2px;background:linear-gradient(90deg,transparent,#e9c98f,transparent);box-shadow:0 0 12px rgba(233,201,143,.7)}
html.xp .xcmp:before{top:0}html.xp .xcmp:after{bottom:0}
html.xp .xcr{display:grid;grid-template-columns:1fr 44px 46px 54px;align-items:center;gap:3px;padding:6px 5px;margin-bottom:6px;font-size:12.5px;line-height:1.25;
 border-radius:12px;background:rgba(255,255,255,.035);border:1px solid rgba(255,255,255,.07)}
html.xp .xcr:last-child{margin-bottom:0}html.xp .xcr span{display:flex;gap:5px;align-items:center;font-size:12px;white-space:nowrap;letter-spacing:-.01em}html.xp .xcr em{font-style:normal;flex:none;font-size:15px}
html.xp .xcr>div{display:grid;place-items:center;height:28px;border-radius:9px}
html.xp .xcr>div:last-child{background:rgba(255,255,255,.06);border:1px solid rgba(226,232,240,.22)}
html.xp .xcr>div.on{box-shadow:inset 0 0 0 1.5px rgba(196,181,253,.8),0 0 10px rgba(139,92,246,.35)}
html.xp .xcr i{font-style:normal;font-weight:800}
html.xp .xcr i.yes{display:inline-grid;place-items:center;width:20px;height:20px;border-radius:6px;background:linear-gradient(180deg,#4ade80,#16a34a);color:#fff;font-size:12px;
 box-shadow:0 0 10px rgba(74,222,128,.55),inset 0 1px 0 rgba(255,255,255,.4)}
html.xp .xcr i.no{color:#fb5a7a;font-size:14px}html.xp .xcr i.tx{font-size:11px;white-space:nowrap;letter-spacing:-.02em}
html.xp .xcr>div:nth-child(2) i.tx{color:#e3a27a}html.xp .xcr>div:nth-child(3) i.tx{color:#f6d08f}html.xp .xcr>div:nth-child(4) i.tx{color:#e5e7eb}
html.xp .xchd{background:none;border:0;padding:2px 6px 4px}
html.xp .xchd b{position:relative;overflow:hidden;display:grid;place-items:center;height:28px;border-radius:9px;font-size:12px;font-weight:800;
 border:1px solid rgba(255,255,255,.55);box-shadow:inset 0 1px 0 rgba(255,255,255,.7),0 4px 12px rgba(0,0,0,.35)}
html.xp .xchd b:after{content:"";position:absolute;top:0;bottom:0;width:40%;left:0;background:linear-gradient(100deg,transparent,rgba(255,255,255,.75),transparent);animation:xShine 3.2s ease-in-out infinite}
html.xp .xchd b.l0{background:linear-gradient(180deg,#f6c39b,#c07a4a 55%,#8e4f2a);color:#4a210c}
html.xp .xchd b.l1{background:linear-gradient(180deg,#fbe3c8,#e2b48a 55%,#b9835a);color:#5a2f12}html.xp .xchd b.l1:after{animation-delay:.4s}
html.xp .xchd b.l2{background:linear-gradient(180deg,#ffffff,#c9d0db 55%,#8f98a6);color:#2a2f38}html.xp .xchd b.l2:after{animation-delay:.8s}
html.xp .xchd b.on{box-shadow:0 0 0 2px rgba(196,181,253,.9),0 0 16px rgba(139,92,246,.6),inset 0 1px 0 rgba(255,255,255,.7)}
html.xp .xup{position:relative;overflow:hidden;display:block;width:100%;margin:14px 0 4px;padding:16px;border:0;border-radius:16px;font:inherit;font-size:16px;font-weight:800;
 color:#2a2f38;background:linear-gradient(180deg,#ffffff,#c9d0db 55%,#8f98a6);box-shadow:0 0 0 1px rgba(255,255,255,.6),0 8px 24px rgba(196,181,253,.35);animation:xUpP 2.2s ease-in-out infinite}
@keyframes xUpP{0%,100%{transform:scale(1)}50%{transform:scale(1.03)}}
html.xp .xup:after{content:"";position:absolute;top:0;bottom:0;width:40%;left:0;background:linear-gradient(100deg,transparent,rgba(255,255,255,.85),transparent);animation:xShine 3.2s ease-in-out infinite}
html.xp .xupc{position:relative;overflow:hidden;display:flex;align-items:center;gap:14px;margin:2px 0 14px;padding:16px;border-radius:22px;cursor:pointer;
 background:linear-gradient(135deg,rgba(139,92,246,.32),rgba(30,22,58,.92) 55%,rgba(226,232,240,.14));border:1px solid rgba(196,181,253,.45);
 box-shadow:0 0 28px rgba(139,92,246,.25),var(--shadow)}
html.xp .xupc .xsh{position:absolute;top:0;bottom:0;left:0;width:40%;background:linear-gradient(100deg,transparent,rgba(255,255,255,.16),transparent);animation:xShine 4s ease-in-out infinite;pointer-events:none}
html.xp .xu-r{flex:none;width:54px;height:54px;border-radius:16px;display:grid;place-items:center;font-size:28px;background:linear-gradient(135deg,#ffffff,#c9d0db 60%,#8f98a6);
 box-shadow:0 6px 18px rgba(196,181,253,.35),inset 0 1px 0 rgba(255,255,255,.8);animation:xUpP 2.4s ease-in-out infinite}
html.xp .xu-b{flex:1;min-width:0}html.xp .xu-t{font-size:17px;font-weight:800;letter-spacing:-.01em}
html.xp .xu-s{font-size:12.5px;color:var(--sub);line-height:1.35;margin:3px 0 9px}
html.xp .xu-p{display:flex;align-items:center;gap:5px}html.xp .xu-p i{flex:1;height:2px;border-radius:2px;background:linear-gradient(90deg,rgba(255,255,255,.15),rgba(255,255,255,.4))}
html.xp .xu-p b{font-size:11px;font-weight:800;padding:3px 8px;border-radius:999px;opacity:.55}
html.xp .xu-p b.q0{background:linear-gradient(180deg,#f6c39b,#a8673c);color:#3b1a08}html.xp .xu-p b.q1{background:linear-gradient(180deg,#fbe3c8,#c99a6e);color:#4a2a10}
html.xp .xu-p b.q2{background:linear-gradient(180deg,#fff,#aab2bd);color:#23272e;opacity:1;box-shadow:0 0 12px rgba(226,232,240,.55)}
html.xp .xu-p b.on{opacity:1;box-shadow:0 0 0 1.5px rgba(196,181,253,.95)}
html.xp .xu-a{flex:none;font-size:26px;color:#c4b5fd}
/* главная: приветствие как на макете — слева «Salom, Имя! 👋», справа кошелёк; ниже строка «Hamyon» со статусом */
html.xp .xgr{display:flex;align-items:center;gap:8px;padding:10px 2px 14px}
html.xp .xg-l{flex:1;min-width:0}
html.xp .xg-nm{font-size:31px;font-weight:800;letter-spacing:-.035em;line-height:1.15;overflow-wrap:anywhere}
html.xp .xg-t{padding:4px 2px 4px 0;background:linear-gradient(100deg,#ffffff 35%,#e9d8ff 70%,#f1d9a0);-webkit-background-clip:text;background-clip:text;color:transparent}
html.xp .xg-w{display:inline-block;transform-origin:70% 70%;animation:xWave 2.6s ease-in-out infinite}
@keyframes xWave{0%,60%,100%{transform:rotate(0)}10%,30%{transform:rotate(16deg)}20%,40%{transform:rotate(-8deg)}}
html.xp .xg-s{font-size:15px;color:var(--sub);margin-top:4px}
html.xp .xg-r{position:relative;flex:none;width:118px;padding-top:22px}
html.xp .xg-wal{width:118px;height:auto;display:block;filter:drop-shadow(0 10px 18px rgba(0,0,0,.5));animation:xFloat 4s ease-in-out infinite}
@keyframes xFloat{0%,100%{transform:translateY(0)}50%{transform:translateY(-5px)}}
html.xp .xg-chip{position:absolute;top:0;right:0;z-index:2;display:inline-flex;align-items:center;gap:5px;padding:4px 10px;border-radius:999px;font-size:12px;font-weight:700;
 background:rgba(30,24,52,.85);border:1px solid rgba(196,181,253,.35);-webkit-backdrop-filter:blur(8px);backdrop-filter:blur(8px)}
html.xp .xg-chip svg{width:14px;height:14px}
html.xp .xg-st{display:flex;align-items:center;gap:10px;padding:12px;margin:0 0 14px}
html.xp .xg-ic{flex:none;width:42px;height:42px;border-radius:12px;display:grid;place-items:center;background:linear-gradient(135deg,#a78bfa,#6d28d9)}
html.xp .xg-ic svg{width:24px;height:24px}
html.xp .xg-tt{flex:1;min-width:0;display:flex;flex-direction:column}html.xp .xg-tt b{font-size:16px}html.xp .xg-tt span{font-size:12.5px;color:var(--sub);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
html.xp .xg-pl{display:flex;gap:6px;flex:none}html.xp .xg-pl>*{white-space:nowrap}
html.xp .xg-pl .tier{margin:0;padding:4px 9px;font-size:12px;cursor:pointer}html.xp .xg-pl .xcb{padding:4px 8px;font-size:11.5px}
/* главная: аналитика покупок */
html.xp .xan{padding:16px 16px 14px;margin:0 0 14px;cursor:pointer}
html.xp .xan-h{display:flex;justify-content:space-between;align-items:center;font-size:15px;font-weight:700}html.xp .xan-ar{color:#c4b5fd;font-size:22px}
html.xp .xan-cap{margin-top:10px;font-size:11.5px;letter-spacing:.08em;text-transform:uppercase;color:var(--sub)}
html.xp .xan-num{font-size:30px;font-weight:800;letter-spacing:-.02em;margin-top:2px}html.xp .xan-num small{font-size:14px;font-weight:500;color:var(--sub)}
html.xp .xan-sub{font-size:13px;color:var(--sub);margin-top:2px}html.xp .xan-sub b.up{color:#4ade80}html.xp .xan-sub b.dn{color:#fb7185}
html.xp .xan-bars{display:grid;grid-template-columns:repeat(6,1fr);gap:8px;align-items:end;height:130px;margin:14px 0 10px}
html.xp .xan-bars .xb{height:100%;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;gap:4px}
html.xp .xan-bars i{width:100%;max-width:30px;border-radius:8px 8px 4px 4px;background:linear-gradient(180deg,rgba(167,139,250,.55),rgba(109,40,217,.35))}
html.xp .xan-bars .on i{background:linear-gradient(180deg,#f6dc9a,#c9963f);box-shadow:0 0 14px rgba(241,217,160,.45)}
html.xp .xan-bars em{font-style:normal;font-size:9.5px;color:var(--sub);white-space:nowrap}html.xp .xan-bars .on em{color:#f1d9a0;font-weight:700}
html.xp .xan-bars span{font-size:11px;color:var(--sub)}html.xp .xan-bars .on span{color:#fff;font-weight:700}
html.xp .xan-ft{display:grid;grid-template-columns:1fr 1fr;gap:10px;border-top:1px solid var(--line);padding-top:12px}
html.xp .xan-ft div{display:flex;flex-direction:column}html.xp .xan-ft span{font-size:11.5px;color:var(--sub)}html.xp .xan-ft b{font-size:15px;margin:2px 0}
/* главная: карта баллов как настоящая золотая карта */
html.xp .xgcard{position:relative;overflow:hidden;aspect-ratio:1.586;border-radius:18px;margin:0 0 14px;padding:18px 20px;box-sizing:border-box;cursor:pointer;color:#3a2708;
 background:linear-gradient(135deg,#fff3d6,#e7c983 40%,#c79a4b 70%,#f1d9a0);box-shadow:0 22px 44px rgba(0,0,0,.6),0 2px 6px rgba(0,0,0,.5),inset 0 1px 0 rgba(255,255,255,.6)}
html.xp .xgcard:active{transform:scale(.985)}
html.xp .xgcard .gsh{position:absolute;top:0;bottom:0;left:0;width:40%;background:linear-gradient(100deg,transparent,rgba(255,255,255,.45),transparent);animation:xShine 5s ease-in-out infinite;pointer-events:none}
html.xp .xgcard .gin{position:relative;z-index:2;height:100%;display:flex;flex-direction:column;justify-content:space-between}
html.xp .xgcard .grow{display:flex;align-items:center;gap:12px}html.xp .xgcard .gsp{justify-content:space-between}html.xp .xgcard .gend{align-items:flex-end}
html.xp .xgcard .glogo{height:22px;width:120px;background:#3a2708;-webkit-mask:url(/static/radi-erp-logo.png) left center/contain no-repeat;mask:url(/static/radi-erp-logo.png) left center/contain no-repeat}
html.xp .xgcard .gnfc{width:22px;height:22px;flex:none}
html.xp .xgcard .gchip{flex:none;width:42px;height:32px;border-radius:7px;position:relative;background:linear-gradient(135deg,#f4f6f8,#aeb4bd 50%,#e6e9ed);box-shadow:inset 0 0 0 1px rgba(0,0,0,.25)}
html.xp .xgcard .gchip:before{content:"";position:absolute;inset:6px 0;border-top:1px solid rgba(0,0,0,.3);border-bottom:1px solid rgba(0,0,0,.3)}
html.xp .xgcard .gchip:after{content:"";position:absolute;inset:0 14px;border-left:1px solid rgba(0,0,0,.3);border-right:1px solid rgba(0,0,0,.3)}
html.xp .xgcard .gpts{font-size:11px;letter-spacing:.14em;text-transform:uppercase;opacity:.7;white-space:nowrap}
html.xp .xgcard .gnum{font-weight:700;letter-spacing:-.01em;line-height:1.05;white-space:nowrap}html.xp .xgcard .gnum small{font-size:13px;font-weight:500;opacity:.8;margin-left:4px}
html.xp .xgcard .gpan{font-family:"SF Mono",ui-monospace,Menlo,monospace;font-size:15px;letter-spacing:.18em;opacity:.85;white-space:nowrap}
html.xp .xgcard .gfz{font-size:12.5px;font-weight:600;color:#1f5f86;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
html.xp .xgcard .glab{font-size:8px;letter-spacing:.14em;text-transform:uppercase;opacity:.55;margin-bottom:2px}
html.xp .xgcard .ghold{font-size:13px;letter-spacing:.1em;text-transform:uppercase;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
html.xp .xgcard .gmore{font-size:13px;font-weight:600;white-space:nowrap}
html.xp .xfaq{padding:2px 16px}html.xp .xfaq details{border-bottom:1px solid var(--line)}html.xp .xfaq details:last-child{border-bottom:0}
html.xp .xfaq summary{list-style:none;cursor:pointer;padding:14px 26px 14px 0;font-weight:700;font-size:15px;position:relative}html.xp .xfaq summary::-webkit-details-marker{display:none}
html.xp .xfaq summary:after{content:"+";position:absolute;right:2px;top:10px;font-size:22px;color:#a78bfa;transition:.2s}html.xp .xfaq details[open] summary:after{transform:rotate(45deg)}
html.xp .xfaq details div{padding:0 0 14px;color:#ddd6fe;font-size:14px;line-height:1.5}
html.xp .xpl{display:flex;margin-bottom:14px}html.xp .xpl button{flex:1;white-space:nowrap;padding:10px 6px}
/* «Стать Silver» — как в XUPING Bonus */
html.xp .su{position:relative;overflow:hidden;margin-bottom:12px;padding:16px;border-radius:22px;border:1px solid rgba(226,232,240,.55);color:#fff;
 background:radial-gradient(120% 90% at 100% 0%,rgba(226,232,240,.28),transparent 55%),linear-gradient(140deg,#2a2d3a 0%,#4b5163 45%,#1c1e28 100%);
 box-shadow:0 10px 34px rgba(203,213,225,.18),inset 0 1px 0 rgba(255,255,255,.25)}
html.xp .su-top{display:flex;align-items:center;gap:12px}
html.xp .su-m{width:52px;height:52px;flex:none;border-radius:50%;display:grid;place-items:center;font-size:28px;
 background:linear-gradient(135deg,#f8fafc,#94a3b8);box-shadow:0 0 20px rgba(226,232,240,.55)}
html.xp .su-k{font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:#cbd5e1}
html.xp .su-t{font-size:19px;font-weight:700;line-height:1.2;background:linear-gradient(90deg,#fff,#cbd5e1);-webkit-background-clip:text;background-clip:text;color:transparent}
html.xp .su-p{display:grid;gap:6px;margin:12px 0;font-size:13.5px;color:#e2e8f0}
html.xp .su-c{text-align:center;padding:11px;border-radius:14px;font-weight:800;font-size:15.5px;color:#1e293b;background:linear-gradient(90deg,#fff,#cbd5e1,#fff)}
html.xp .su-off .su-c{background:rgba(255,255,255,.16);color:#e2e8f0;border:1px dashed rgba(226,232,240,.5)}
/* бонусы, долг, рассрочка, замороженный */
html.xp .card.xs{position:relative;overflow:hidden;padding:26px 28px 24px;color:#fff;
 background:radial-gradient(120% 130% at 80% 20%,#201e25 0%,#141318 55%,#08070b 100%);border:1px solid rgba(214,182,128,.55);
 box-shadow:0 18px 44px rgba(0,0,0,.55)}
html.xp .card.xs:before{display:block;content:"";position:absolute;left:9px;top:9px;right:9px;bottom:9px;width:auto;height:auto;
 border:1px solid rgba(214,182,128,.5);border-radius:14px;background:none;pointer-events:none}
html.xp .card.xs:after{display:none}html.xp .card.xs .ic{display:none}
html.xp .card.xs .xl{width:132px;aspect-ratio:1130/209;margin-bottom:18px;background:linear-gradient(180deg,#ead2a6,#bf9a63);
 -webkit-mask:url(/static/radi-erp-logo.png) left center/contain no-repeat;mask:url(/static/radi-erp-logo.png) left center/contain no-repeat}
html.xp .card.xs .cap{color:#cfccd6;letter-spacing:.06em;font-weight:600}html.xp .card.xs .num{color:#fff}
html.xp .card.xs .num small{color:#e8e6ee}html.xp .card.xs .mini{color:#a9a5b3}
html.xp .card.xs.frzc .cap{color:#7cc4ee}
html.xp .xcard .xsh{position:absolute;top:0;left:0;width:42%;height:100%;pointer-events:none;z-index:6;
 background:linear-gradient(100deg,transparent,rgba(255,236,200,.24),transparent);animation:xShine 3.2s ease-in-out infinite}
html.xp .xcard{animation:xGlow 3.2s ease-in-out infinite}
@keyframes xShine{0%{transform:translateX(-120%) skewX(-12deg)}60%,100%{transform:translateX(320%) skewX(-12deg)}}
@keyframes xGlow{0%,100%{box-shadow:0 18px 44px rgba(0,0,0,.55),0 0 0 rgba(214,182,128,0)}50%{box-shadow:0 18px 44px rgba(0,0,0,.55),0 0 26px rgba(214,182,128,.28)}}
html.xp .xcard{position:relative;overflow:hidden;margin:0 0 14px;aspect-ratio:1.62/1;border-radius:22px;cursor:pointer;
 background:radial-gradient(120% 130% at 78% 38%,#201e25 0%,#141318 52%,#08070b 100%);border:1px solid rgba(214,182,128,.55);
 box-shadow:0 18px 44px rgba(0,0,0,.55),inset 0 0 0 1px rgba(0,0,0,.6);color:#fff;-webkit-tap-highlight-color:transparent}
html.xp .xcard:active{transform:scale(.985)}
html.xp .xcard .xf{position:absolute;inset:4.2% 3.2%;border:1px solid rgba(214,182,128,.6);border-radius:14px;pointer-events:none;z-index:3}
html.xp .xcard .xd{position:absolute;width:9px;height:9px;transform:translate(-50%,-50%) rotate(45deg);border:1px solid rgba(214,182,128,.85);
 background:#141318;z-index:4}
html.xp .xcard .xd.t{left:47%;top:4.2%}html.xp .xcard .xd.l{left:3.2%;top:52%}html.xp .xcard .xd.r{left:96.8%;top:52%}
html.xp .xcard .xart{position:absolute;right:4.5%;top:5%;width:42%;aspect-ratio:826/756;background:url(/static/xp-card-art.jpg) center/100% 100% no-repeat;z-index:2;
 -webkit-mask-image:linear-gradient(to bottom,transparent 0,#000 7%,#000 70%,transparent 100%),linear-gradient(to right,transparent 0,#000 11%,#000 93%,transparent 100%);-webkit-mask-composite:source-in;
 mask-image:linear-gradient(to bottom,transparent 0,#000 7%,#000 70%,transparent 100%),linear-gradient(to right,transparent 0,#000 11%,#000 93%,transparent 100%);mask-composite:intersect}
html.xp .xcard .xb{position:absolute;left:8%;top:14%;bottom:10%;right:8%;z-index:5;display:flex;flex-direction:column}
html.xp .xcard .xlogo{width:40%;aspect-ratio:1130/209;background:linear-gradient(180deg,#ead2a6,#bf9a63);
 -webkit-mask:url(/static/radi-erp-logo.png) left center/contain no-repeat;mask:url(/static/radi-erp-logo.png) left center/contain no-repeat}
html.xp .xcard .xcap{margin-top:auto;font-size:12.5px;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:#cfccd6}
html.xp .xcard .xcap{display:flex;align-items:center;gap:8px}
html.xp .xwal{display:inline-flex;width:26px;height:26px;flex:none;filter:drop-shadow(0 0 8px rgba(255,200,110,.35))}html.xp .xwal svg{width:26px;height:26px}
html.xp .xcard .xnum{font-weight:800;line-height:1.05;margin-top:4px;letter-spacing:-.01em;white-space:nowrap;text-shadow:0 2px 12px rgba(0,0,0,.6)}
html.xp .xcard .xnum small{font-size:14px;font-weight:500;color:#e8e6ee;margin-left:2px}
html.xp .xcard .xfz{margin-top:6px;font-size:12px;font-weight:500;color:#5db4e3;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:100%}
html.xp .xcard .xbot{display:flex;align-items:flex-end;justify-content:space-between;gap:10px;margin-top:auto;padding-top:8px}
html.xp .xcard .xmore{font-size:14.5px;font-weight:600;color:#fff;white-space:nowrap}html.xp .xcard .xmore span{margin-left:8px;opacity:.85}
html.xp .xcard .xname{font-size:17px;font-weight:300;letter-spacing:.01em;color:#dcbd8c;text-align:right;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
 text-shadow:0 1px 10px rgba(0,0,0,.9)}
html.xp .hdr .ava .ini.lg{background:#fff;padding:18%}html.xp .hdr .ava .ini.lg img{width:100%;height:auto;border:0;border-radius:0;background:none;object-fit:contain}
html.xp .bonus{background:linear-gradient(135deg,#a78bfa 0%,#7c3aed 55%,#4c1d95 100%);border:1px solid rgba(196,181,253,.45);
 box-shadow:0 18px 40px rgba(124,58,237,.38),inset 0 1px 0 rgba(255,255,255,.3);color:#fff}
html.xp .bonus:before{background:rgba(255,255,255,.12)}html.xp .bonus:after{background:rgba(255,255,255,.07)}
html.xp .bonus .ic{background:rgba(255,255,255,.2);box-shadow:none}html.xp .bonus .cap{color:rgba(255,255,255,.85)}
html.xp .bonus .num small,html.xp .bonus .mini{color:rgba(255,255,255,.88)}
html.xp .dcard{background:var(--glass);border:1px solid rgba(248,113,113,.45);box-shadow:var(--shadow)}
html.xp .dcard:before,html.xp .dcard:after,html.xp .icard:before,html.xp .icard:after,html.xp .frzc:before,html.xp .frzc:after{display:none}
html.xp .dcard .ic,html.xp .debt .ic{background:linear-gradient(150deg,#fca5a5,#ef4444 55%,#7f1d1d);box-shadow:0 6px 18px rgba(239,68,68,.35)}
html.xp .dcard .cap,html.xp .dcard .num,html.xp .debt .num,html.xp .da b{color:#f87171}html.xp .dcard .num small{color:var(--sub)}
html.xp .dcard .mini,html.xp .dcard .more{color:var(--ink)}
html.xp .icard{background:var(--glass);border:1px solid rgba(167,139,250,.45);box-shadow:var(--shadow)}html.xp .icard .mini{color:var(--sub)}
html.xp .bcard:before,html.xp .bcard:after{display:none}html.xp .bcard{background:var(--glass);border:1px solid rgba(167,139,250,.45);box-shadow:var(--shadow)}html.xp .bcard .mini{color:var(--sub)}
html.xp .frzc{background:var(--glass);border:1px solid rgba(96,165,250,.45);box-shadow:var(--shadow)}
html.xp .frzc .ic{background:linear-gradient(150deg,#bfdbfe,#3b82f6 55%,#1e3a8a)}html.xp .frzc .cap{color:#93c5fd}html.xp .frzc .mini{color:var(--sub)}
html.xp .debt{border-color:rgba(248,113,113,.45)}html.xp .dt b{color:var(--ink)}html.xp .dl,html.xp .dr{border-color:var(--line)}
html.xp .tag{background:rgba(139,92,246,.18);color:var(--acc)}
.ctseg{display:flex;overflow-x:auto;margin:0 0 14px;scrollbar-width:none}.ctseg button{white-space:nowrap;flex:1;padding:6px 7px;font-size:12.5px}
.agok{background:rgba(34,197,94,.14)!important;color:#16a34a!important}.agno{background:rgba(245,158,11,.16)!important;color:#d97706!important}
.agbtn{width:100%;border:0;font-family:inherit;text-align:left;color:inherit;cursor:pointer}.agbtn.ok span{color:#16a34a}
.agdoc{padding:18px 16px;font-size:13.5px;line-height:1.5}.agdoc h3{margin:0 0 8px;font-size:17px;line-height:1.3}.agdoc h4{margin:16px 0 6px;font-size:14.5px}
.agdoc p{margin:0 0 7px}.aghead{font-size:13px;opacity:.75;padding-bottom:10px;border-bottom:.5px solid var(--line)}
.agchk{padding:14px 16px}.agchk label{display:flex;gap:10px;align-items:flex-start;padding:9px 0;font-size:14px;line-height:1.35;cursor:pointer}
.agchk input{width:22px;height:22px;flex:none;margin:0;accent-color:#7a55e0}
.agok-btn{width:100%;margin-top:12px;border:0;border-radius:14px;padding:15px;font:700 16px inherit;font-family:inherit;background:#7a55e0;color:#fff;cursor:pointer}
.agok-btn:disabled{opacity:.4;cursor:default}#ag-need{text-align:center;margin-top:8px}
.agdone{padding:16px;text-align:center;font-weight:700;font-size:16px;color:#16a34a}.agdone span{display:block;font-weight:500;font-size:13px;opacity:.75;margin-top:4px;color:var(--ink)}
.xbtn{border:0;font-family:inherit;margin-top:6px;cursor:pointer;text-align:left}.xbtn.xon{background:#7a55e0;color:#fff}.xbtn.xoff{opacity:.5}
html.xp .xbtn.xon{background:linear-gradient(90deg,#8b5cf6,#6d28d9);color:#fff}
html.xp .sec span,html.xp .back{color:var(--acc)}html.xp .dh{color:var(--sub)}
html.xp .row{border-bottom-color:var(--line)}html.xp .rt b{font-weight:600}html.xp .rt div{color:var(--sub)}
html.xp .am{font-variant-numeric:tabular-nums}html.xp .chev{color:var(--acc)}
html.xp .pos,html.xp .am div{color:#34d399}html.xp .neg{color:#f87171}
html.xp .ph-slide{background:var(--glass)}
html.xp .mgr .av{background:var(--icon);box-shadow:0 8px 20px rgba(124,58,237,.35)}html.xp .mgr button{background:linear-gradient(135deg,#8b5cf6,#6d28d9)}
/* Канал, Квитанции, Новости */
html.xp .lnk{display:flex;align-items:center;gap:14px;margin-bottom:12px;cursor:pointer}html.xp .lnk:active{transform:scale(.985)}
html.xp .lnk .fi{width:48px;height:48px;border-radius:16px;flex:none;display:grid;place-items:center;font-size:24px;background:var(--icon);
 box-shadow:inset 0 1px 0 rgba(255,255,255,.4),inset 0 -6px 12px rgba(46,16,101,.5),0 6px 18px rgba(124,58,237,.42)}
html.xp .lnk b{display:block;font-size:17px}html.xp .lnk span{font-size:13px;color:var(--sub)}html.xp .lnk .ar{margin-left:auto;font-size:26px;color:var(--acc)}
.lnk{display:flex;align-items:center;gap:14px;margin-bottom:12px;cursor:pointer}.lnk .fi{width:44px;height:44px;border-radius:14px;flex:none;display:grid;place-items:center;font-size:22px}
.lnk b{display:block;font-size:16px}.lnk span{font-size:13px;opacity:.7}.lnk .ar{margin-left:auto;font-size:24px}
.lnk.exoff{opacity:.45;filter:grayscale(1)}.exqr{background:#fff;border-radius:16px;padding:10px;width:min(260px,72vw);margin:14px auto}.exqr svg{width:100%;height:auto;display:block}
html.xp .nw{padding:12px 0;border-top:1px solid var(--line);white-space:pre-line;font-size:14.5px;line-height:1.45}
html.xp .nw:first-of-type{border-top:0}html.xp .nw i{display:block;font-style:normal;font-size:12px;color:var(--sub);margin-top:4px}
html.xp .nh{font-size:19px;font-weight:700;margin:0 0 6px}
html.xp .rcg{display:grid;grid-template-columns:1fr 1fr;gap:10px}html.xp .rcg button{border:1px solid var(--line);border-radius:16px;overflow:hidden;
 background:var(--glass);padding:0;color:inherit;font:inherit;text-align:left}
html.xp .rcg img{width:100%;aspect-ratio:1;object-fit:cover;display:block}html.xp .rcg div{padding:8px 10px;font-size:12px;color:var(--sub)}
html.xp #rcv{position:fixed;inset:0;z-index:20;background:rgba(0,0,0,.92);display:flex;flex-direction:column;align-items:center;justify-content:center;
 gap:10px;padding:20px;color:var(--sub);font-size:13px}html.xp #rcv img{max-width:100%;max-height:80vh;border-radius:12px}
html.xp .toast{position:fixed;left:14px;right:14px;bottom:24px;z-index:30;padding:13px 15px;border-radius:14px;background:rgba(32,24,60,.96);
 border:1px solid rgba(168,140,255,.3);color:#f5f3ff;font-size:14px;box-shadow:0 10px 30px rgba(0,0,0,.4)}
html.xp .e{color:var(--sub)}
html.xp .load .xl{font-size:22px;font-weight:700;letter-spacing:.32em;color:var(--acc);animation:pulse 1.4s ease-in-out infinite}
.rh{position:fixed;inset:0;z-index:40;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;padding:24px 24px 130px;
 background:radial-gradient(120% 60% at 100% 0%,#ffe1ee 0%,rgba(255,225,238,0) 60%),radial-gradient(90% 50% at 0% 40%,#fff0f6 0%,rgba(255,240,246,0) 70%),#fbf6f8}
.rh-ic{width:124px;height:124px;border-radius:38px;display:grid;place-items:center;font-size:56px;margin-bottom:28px;background:linear-gradient(160deg,#fff,#ffeaf3);
 box-shadow:0 18px 44px rgba(226,104,156,.28),inset 0 0 0 1px rgba(239,127,176,.18)}.rh-ic svg{width:76px;height:76px}
.rh-t{font-size:25px;font-weight:700;letter-spacing:-.02em;line-height:1.2;margin-bottom:10px}
.rh-s{font-size:15.5px;line-height:1.45;color:#6e6e73;max-width:320px}.rh-s span{display:block;margin-top:8px;font-size:13.5px;color:var(--sub)}
.rh-e{margin-top:18px;padding:10px 14px;border-radius:14px;background:rgba(226,60,90,.1);color:#c2264b;font-size:14px;line-height:1.4;max-width:320px}
.rh-b{position:fixed;left:20px;right:20px;max-width:480px;margin:0 auto;bottom:calc(24px + env(safe-area-inset-bottom));height:56px;border:0;border-radius:18px;
 background:linear-gradient(135deg,#f285b5,#e2689c);color:#fff;font-family:inherit;font-size:17px;font-weight:700;box-shadow:0 12px 28px rgba(226,104,156,.4)}
.rh-b:disabled{opacity:.6}
</style><script>if (/[?&]bot=main\b/.test(location.search)) { document.documentElement.classList.add("xp"); document.title = "XUPING"; }</script></head><body><div class="w" id="app"><div class="load"><img src="/static/radi-jewelry.jpg" alt=""></div></div>
<script>
const XP = document.documentElement.classList.contains("xp");
if (XP) document.querySelector(".load").innerHTML = '<div class="xl">XUPING</div>';
const tg = window.Telegram && Telegram.WebApp;
if (tg) { tg.ready(); tg.expand(); try { const bg = XP ? "#06050c" : "#fbf6f8"; tg.setHeaderColor(bg); tg.setBackgroundColor(bg); } catch (e) {} }
const I = {
 bag: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M6 7h12l1 13H5L6 7z"/><path d="M9 7a3 3 0 0 1 6 0"/></svg>',
 cal: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"><rect x="4" y="5" width="16" height="15" rx="3"/><path d="M4 10h16M9 3v4M15 3v4"/></svg>',
 gift: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="9" width="16" height="11" rx="2"/><path d="M3 9h18M12 9v11M12 9c-2-4-6-4-6-1.5S10 9 12 9zm0 0c2-4 6-4 6-1.5S14 9 12 9z"/></svg>',
 cake: '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="#e2689c" stroke-width="1.8" stroke-linecap="round"><path d="M4 20h16v-6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v6zM4 16c2 1.3 4 1.3 6 0s4-1.3 6 0 3 1 4 0M12 12V8M12 5.5v.5"/></svg>',
 bill: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"><path d="M6 3h12v18l-3-2-3 2-3-2-3 2V3z"/><path d="M9 8h6M9 12h6"/></svg>',
 sparkle: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8L12 3zM19 16l.7 2 2 .7-2 .7-.7 2-.7-2-2-.7 2-.7.7-2z"/></svg>'};
const L = {
 uz: {hi: "Salom, {n}!", bd: "Tug'ilgan kun", total: "Jami xaridlar", month: "Shu oy", n: "ta xarid", none_m: "Bu oyda xaridlar yo'q",
  pts: "Bonus ballaringiz", frz: "muzlatilgan", till: "gacha", buys: "Xaridlar", none: "Hali xarid yo'q", debt: "Faol qarz", dact: "Har bir xarid bo'yicha:", of: "{a} dan", late: "muddati o'tgan", due: "muddat",
  paid: "to'langan", ret: "Qaytarish", ms: "RADI ERP dan <b>{ms} ms</b> da yuklandi", cur: "so'm", slide: ["Yangi kolleksiya", "Tez orada — eng go'zal taqinchoqlar"],
  xr: "Xarid", k_manual: "Qo'lda qo'shildi", inv: "Investitsiyalar", inv_s: "Kapital tovarda ishlaydi — savdo foydasidan ulush", ch: "Kanal", ch_s: "Xaridorlar uchun yopiq kanal — shaxsiy havola", rc: "Kvitansiyalar", rc_s: "Yetkazib berish kvitansiyalari", rc_n: "ta kvitansiya",
  rc_e: "Hozircha kvitansiyalar yo'q — buyurtmangiz yuborilganda bu yerda paydo bo'ladi", rc_x: "Yopish uchun bosing", nw: "📰 Yangiliklar", nw_e: "Hozircha yangiliklar yo'q",
  su: ["Bronza → Silver", "Silver darajasiga ko'tariling", "Maxsus Silver narxlar", "Shaxsiy menejer — tanlash va buyurtmada yordam", "Yopiq takliflar va yangi kolleksiyalar birinchi bo'lib", "Silver bo'lish", "Tez orada"],
  ex_ct: "Almashtirish: {l} / {t}", b_got: "Bonus olindi", b_pts: "ballarda",
  ex: "Almashtirish", ex_left: "Qoldi: {l} / {a} · faqat {d} kunlari", ex_no: "Sizda mahsulotni almashtirish imkoniyati yo'q", ex_fri: "Almashtirish faqat {d} kunlari mumkin",
  ex_dn: ["dushanba", "seshanba", "chorshanba", "payshanba", "juma", "shanba", "yakshanba"], ex_and: " va ",
  ex_warn: "Hozir bossangiz, 1 ta almashtirish ishlatiladi (yonib ketadi). Davom etasizmi?", ex_qr: "Ushbu QR-kodni sotuvchiga ko'rsating", ex_valid: "Faqat bugun amal qiladi",
  ex_done: "✅ Almashtirish bajarildi", ex_n: "Almashtirish №{n} / {t}", ex_code: "Kod", ex_open: "Bugungi QR-kod", ex_get: "QR olish", ex_none: "Almashtirish yo'q", ex_exp: "Almashtirish muddati tugagan", ex_till: "{d} gacha",
  more: "Batafsil", mgr: "Sizning menejeringiz", write: "Yozish", inst: "Bo'lib to'lash", instH: "Uzum Nasiya, Iman, Variant, Anor Bank orqali xaridlar", contracts: "ta shartnoma", nocontract: "Shartnoma raqami yo'q", dcount: "ta xarid", nearest: "eng yaqin muddat", back: "Orqaga", act: "Faol", frzT: "Muzlatilgan", actH: "Ballar va bonuslar — xaridda ishlatish mumkin", frzH: "Bo'lib to'lash (Uzum Nasiya, Variant, Iman, Anor Bank) bonuslari — muddati kelganda o'zi faollashadi", hist: "Tarix", noh: "Hali harakat yo'q", nofrz: "Muzlatilgan bonus yo'q", k_earn: "Xarid uchun ball", k_spend: "Xaridda ishlatildi", k_bonus: "Bonus", k_release: "Muzdan chiqarildi", k_expire: "Muddati tugadi", k_adjust: "Tuzatish", k_import: "BILLZ dan o'tkazildi", sale: "Xarid", contract: "Shartnoma", byday: "Kunlar bo'yicha", d_buy: "Qarzga xarid", d_pay: "To'lov", nodebt: "Faol qarz yo'q", left: "qoldi",
  nolink: "Avval botda /start bosing va raqamingizni yuboring.", err: "Botdagi «📱 Kabinet» tugmasi orqali oching.", all: "Hammasi"},
 ru: {hi: "Привет, {n}!", bd: "День рождения", total: "Всего покупок", month: "Этот месяц", n: "покупок", none_m: "В этом месяце покупок нет",
  pts: "Ваши бонусные баллы", frz: "заморожено", till: "до", buys: "Покупки", none: "Покупок пока нет", debt: "Активный долг", dact: "По каждой покупке:", of: "из {a}", late: "просрочен", due: "до",
  paid: "оплачено", ret: "Возврат", ms: "Загружено из RADI ERP за <b>{ms} мс</b>", cur: "сум", slide: ["Новая коллекция", "Скоро — самые красивые украшения"],
  xr: "Покупка", k_manual: "Начислено вручную", inv: "Инвестиции", inv_s: "Капитал работает в товаре — доля прибыли от продаж", ch: "Канал", ch_s: "Закрытый канал для покупателей — личная ссылка", rc: "Квитанции", rc_s: "Квитанции о доставке", rc_n: "шт.",
  rc_e: "Квитанций пока нет — появятся здесь, когда ваш заказ отправят", rc_x: "Нажмите, чтобы закрыть", nw: "📰 Новости", nw_e: "Новостей пока нет",
  su: ["Bronza → Silver", "Повысьте уровень до Silver", "Специальные цены Silver", "Личный менеджер — поможет с выбором и заказом", "Закрытые предложения и новые коллекции первыми", "Стать Silver", "Скоро"],
  ex_ct: "Обмен: {l} из {t}", b_got: "Бонус получен", b_pts: "в баллах",
  ex: "Обмен", ex_left: "Осталось: {l} из {a} · только: {d}", ex_no: "У вас нет возможности обменять товар", ex_fri: "Обмен можно только в эти дни: {d}",
  ex_dn: ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"], ex_and: ", ",
  ex_warn: "Нажав сейчас, вы используете 1 обмен (он сгорит). Продолжить?", ex_qr: "Покажите этот QR-код продавцу", ex_valid: "Действует только сегодня",
  ex_done: "✅ Обмен выполнен", ex_n: "Обмен №{n} из {t}", ex_code: "Код", ex_open: "QR-код на сегодня", ex_get: "получить QR", ex_none: "Обмена нет", ex_exp: "Срок обмена истёк", ex_till: "до {d}",
  more: "Подробнее", mgr: "Ваш менеджер", write: "Написать", inst: "Рассрочки", instH: "Покупки через Uzum Nasiya, Iman, Variant, Anor Bank", contracts: ["договор", "договора", "договоров"], nocontract: "Номер договора не указан", dcount: ["покупка", "покупки", "покупок"], nearest: "ближайший срок", back: "Назад", act: "Активные", frzT: "Замороженные", actH: "Баллы и бонусы — можно потратить на покупку", frzH: "Бонусы за рассрочку (Uzum Nasiya, Variant, Iman, Anor Bank) — в срок сами станут активными", hist: "История", noh: "Пока нет движений", nofrz: "Замороженных бонусов нет", k_earn: "Баллы за покупку", k_spend: "Списано в покупке", k_bonus: "Бонус", k_release: "Разморожено", k_expire: "Сгорело", k_adjust: "Корректировка", k_import: "Перенос из BILLZ", sale: "Покупка", contract: "Договор", byday: "По датам", d_buy: "Покупка в долг", d_pay: "Оплата", nodebt: "Активного долга нет", left: "осталось",
  nolink: "Сначала нажмите /start в боте и отправьте номер.", err: "Откройте через кнопку «📱 Кабинет» в боте.", all: "Все"},
 en: {hi: "Hello, {n}!", bd: "Birthday", total: "Total purchases", month: "This month", n: "purchases", none_m: "No purchases this month",
  pts: "Your bonus points", frz: "frozen", till: "until", buys: "Purchases", none: "No purchases yet", debt: "Active debt", dact: "By purchase:", of: "of {a}", late: "overdue", due: "due",
  paid: "paid", ret: "Return", ms: "Loaded from RADI ERP in <b>{ms} ms</b>", cur: "UZS", slide: ["New collection", "Coming soon — the most beautiful jewelry"],
  xr: "Purchase", k_manual: "Added manually", inv: "Investments", inv_s: "Your capital works in goods — a share of sales profit", ch: "Channel", ch_s: "Private channel for customers — personal link", rc: "Receipts", rc_s: "Delivery receipts", rc_n: "receipts",
  rc_e: "No receipts yet — they will appear here when your order is shipped", rc_x: "Tap to close", nw: "📰 News", nw_e: "No news yet",
  su: ["Bronza → Silver", "Upgrade to Silver", "Special Silver prices", "A personal manager to help you choose and order", "Private offers and new collections first", "Become Silver", "Soon"],
  ex_ct: "Exchange: {l} of {t}", b_got: "Bonus received", b_pts: "in points",
  ex: "Exchange", ex_left: "Left: {l} of {a} · {d} only", ex_no: "You have no product exchanges available", ex_fri: "Exchange is available only on: {d}",
  ex_dn: ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"], ex_and: ", ",
  ex_warn: "If you continue now, 1 exchange will be used up. Continue?", ex_qr: "Show this QR code to the seller", ex_valid: "Valid today only",
  ex_done: "✅ Exchange completed", ex_n: "Exchange #{n} of {t}", ex_code: "Code", ex_open: "Today's QR code", ex_get: "get QR", ex_none: "No exchange", ex_exp: "Exchange period ended", ex_till: "until {d}",
  more: "Details", mgr: "Your manager", write: "Message", inst: "Installments", instH: "Purchases via Uzum Nasiya, Iman, Variant, Anor Bank", contracts: ["contract", "contracts"], nocontract: "No contract number", dcount: ["purchase", "purchases"], nearest: "next due", back: "Back", act: "Active", frzT: "Frozen", actH: "Points and bonuses — can be used for purchases", frzH: "Installment bonuses (Uzum Nasiya, Variant, Iman, Anor Bank) — become active automatically on the date", hist: "History", noh: "No activity yet", nofrz: "No frozen bonuses", k_earn: "Points for purchase", k_spend: "Spent on purchase", k_bonus: "Bonus", k_release: "Unfrozen", k_expire: "Expired", k_adjust: "Adjustment", k_import: "Moved from BILLZ", sale: "Purchase", contract: "Contract", byday: "By date", d_buy: "Purchase on credit", d_pay: "Payment", nodebt: "No active debt", left: "left",
  nolink: "First press /start in the bot and share your number.", err: "Open it with the «📱 Cabinet» button in the bot.", all: "All"}};
const esc = s => String(s == null ? "" : s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const pl = (n, f) => !Array.isArray(f) ? f : f.length === 2 ? f[n === 1 ? 0 : 1]
  : f[n % 10 === 1 && n % 100 !== 11 ? 0 : n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 10 || n % 100 >= 20) ? 1 : 2];
const m = v => Math.round(v || 0).toLocaleString("ru-RU").replace(/,/g, " ");
const open = u => { try { if (/^https:\/\/t\.me\//.test(u)) return tg.openTelegramLink(u); tg.openLink(u); } catch (e) { location.href = u; } };
const haptic = () => { try { tg.HapticFeedback.selectionChanged(); } catch (e) {} };
// «👛 Hamyon» из нижнего меню — без подписи Telegram: вход по номеру (токен с главной страницы кабинета, clientauth.py)
const WALLET = `<svg viewBox="0 0 64 64" aria-hidden="true"><defs>
<linearGradient id="xw1" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#ffe9b8"/><stop offset=".55" stop-color="#e3a94b"/><stop offset="1" stop-color="#9c6a1f"/></linearGradient>
<linearGradient id="xw2" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#8b5cf6"/><stop offset="1" stop-color="#5b21b6"/></linearGradient></defs>
<rect x="10" y="12" width="36" height="16" rx="4" transform="rotate(-12 28 20)" fill="url(#xw1)" opacity=".9"/>
<rect x="6" y="20" width="52" height="36" rx="9" fill="url(#xw2)"/><rect x="6" y="20" width="52" height="9" rx="4.5" fill="#fff" opacity=".12"/>
<rect x="38" y="31" width="22" height="14" rx="7" fill="url(#xw1)"/><circle cx="45" cy="38" r="3" fill="#5b21b6"/></svg>`;
const clTok = () => { try { return localStorage.getItem("xp_cl") || ""; } catch (e) { return ""; } };
// RADI Hamyon: свой вход по номеру (radiauth.py) — свой токен «rd:…» в памяти телефона и облаке Telegram; к XUPING не относится
const RDK = "rd_cl", RD_WALLET = WALLET.replace(/xw1/g, "rw1").replace(/xw2/g, "rw2").replace("#8b5cf6", "#f59ac2").replace(/#5b21b6/g, "#d9558d");
let rdForce = false;  // подпись Telegram устарела — берём токен
const rdTok = {get() { try { return localStorage.getItem(RDK) || ""; } catch (e) { return ""; } },
  set(v) { try { localStorage.setItem(RDK, v); } catch (e) {} try { tg.CloudStorage.setItem(RDK, v); } catch (e) {} },
  del() { try { localStorage.removeItem(RDK); } catch (e) {} try { tg.CloudStorage.removeItem(RDK); } catch (e) {} }};
const rdCloud = () => new Promise(ok => { try { const h = setTimeout(() => ok(""), 1500);
  tg.CloudStorage.getItem(RDK, (e, v) => { clearTimeout(h); ok(e ? "" : v || ""); }); } catch (e) { ok(""); } });
const rdInit = () => { const s = (tg && tg.initData) || "", k = rdTok.get(); return s && !(rdForce && k) ? s : k ? "rd:" + k : ""; };
function rdScreen(html) { let el = document.getElementById("rh"); if (!el) { el = document.createElement("div"); el.id = "rh"; document.body.appendChild(el); } el.innerHTML = `<div class="rh">${html}</div>`; return el; }
function rdPhone(msg) {
  rdScreen(`<div class="rh-ic">${RD_WALLET}</div><div class="rh-t">Telefon raqamingizni yuboring</div>
    <div class="rh-s">Hamyon ochilishi uchun raqamingizni bir marta yuboring<span>Отправьте номер один раз — и кошелёк откроется</span></div>
    ${msg ? `<div class="rh-e">${msg}</div>` : ""}<button class="rh-b" id="rh-b">Yuborish · Отправить</button>`);
  const b = document.getElementById("rh-b");
  b.onclick = () => {
    const old = () => rdPhone("Telegram'ni yangilang yoki chapdagi «Hamyon» tugmasini bosing<br>Обновите Telegram или нажмите «Hamyon» слева");
    b.disabled = true;
    try { tg.requestContact((shared, res) => { if (!shared) { b.disabled = false; return; } const x = res && res.response; x ? rdLogin(x) : old(); }); }
    catch (e) { old(); }
  };
}
async function rdLogin(response) {
  for (let i = 0; i < 4; i++) {
    let j;
    try { j = await (await fetch("/api/erptest/login", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({response})})).json(); }
    catch (e) { return rdPhone("Internet yo'q · Нет интернета"); }
    if (j.ok) { rdTok.set(j.token); rdForce = true; return boot(); }
    if (j.why === "not_client") return rdDenied();
    if (j.why !== "sign") break;
    await new Promise(ok => setTimeout(ok, 1200));  // бот ещё не получил карточку с номером — подождать
  }
  rdPhone("Qaytadan urinib ko'ring · Попробуйте ещё раз");
}
function rdDenied() {  // номера нет у компании RADI — кабинет закрывается
  rdScreen(`<div class="rh-ic">🔒</div><div class="rh-t">Hamyon faqat RADI mijozlari uchun</div>
    <div class="rh-s">Bu raqam mijozlar bazamizda topilmadi<span>Только для клиентов RADI — этот номер не найден в базе</span></div>`);
  setTimeout(() => { try { tg.close(); } catch (e) {} }, 4000);
}
const tgInit = () => !XP ? rdInit() : (tg && tg.initData) || (clTok() ? "cl:" + clTok() : "");
const post = (url, body) => fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(Object.assign({initData: tgInit()}, body))});
let D = null, lang = "uz", timer = null, t0 = performance.now(), loadMs = 0;
function slider(t) {
  const list = D.slides || [];
  const items = list.length ? list.map(s => `<div class="slide" ${s.link ? `data-link="${esc(s.link)}"` : ""}><img src="${esc(s.url)}" alt="" loading="lazy"></div>`).join("")
    : `<div class="slide ph-slide"><i></i><b>${t.slide[0]}</b><span>${t.slide[1]}</span></div>`;
  return `<div class="sl"><div class="track" id="trk">${items}</div></div>${list.length > 1 ? `<div class="dots" id="dots">${list.map((_, i) => `<i class="${i ? "" : "on"}"></i>`).join("")}</div>` : '<div style="height:14px"></div>'}`;
}
function bindSlider() {
  const trk = document.getElementById("trk"), dots = document.getElementById("dots");
  trk.querySelectorAll("[data-link]").forEach(s => s.onclick = () => open(s.dataset.link));
  if (!dots) return;
  const n = dots.children.length, step = () => trk.firstElementChild.offsetWidth + 12, at = () => Math.round(trk.scrollLeft / step());
  trk.onscroll = () => [...dots.children].forEach((d, i) => d.classList.toggle("on", i === at()));
  clearInterval(timer);
  timer = setInterval(() => { if (document.hidden) return; const i = (at() + 1) % n; trk.scrollTo({left: i * step(), behavior: "smooth"}); }, 4500);
  trk.addEventListener("touchstart", () => clearInterval(timer), {passive: true, once: true});
}
const XGC = {uz: ["Karta egasi", "A'zo"], ru: ["Владелец карты", "С нами с"]};
XGC.en = XGC.ru;
const WALLET3D = `<svg viewBox="0 0 160 140" class="xg-wal"><defs>
 <linearGradient id="wl" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#b07a4f"/><stop offset=".55" stop-color="#8a5634"/><stop offset="1" stop-color="#5e3820"/></linearGradient>
 <linearGradient id="wf" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#c48d5f"/><stop offset="1" stop-color="#94603b"/></linearGradient>
 <linearGradient id="wc" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#fff1b8"/><stop offset=".5" stop-color="#f2c24b"/><stop offset="1" stop-color="#b9851d"/></linearGradient>
 <linearGradient id="wp" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#a78bfa"/><stop offset="1" stop-color="#5b21b6"/></linearGradient>
 <linearGradient id="wk" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#ffe08a"/><stop offset="1" stop-color="#c8901f"/></linearGradient>
 <radialGradient id="wg" cx=".5" cy=".55" r=".5"><stop offset="0" stop-color="#8b5cf6" stop-opacity=".55"/><stop offset="1" stop-color="#8b5cf6" stop-opacity="0"/></radialGradient></defs>
 <ellipse cx="84" cy="78" rx="78" ry="62" fill="url(#wg)"/>
 <rect x="52" y="22" width="58" height="40" rx="6" fill="url(#wp)" transform="rotate(-12 81 42)"/>
 <circle cx="98" cy="30" r="18" fill="url(#wc)" stroke="#a87412" stroke-width="2"/><text x="98" y="37" text-anchor="middle" font-size="20" font-weight="800" fill="#8a5a0a">$</text>
 <rect x="34" y="42" width="104" height="74" rx="14" fill="url(#wl)"/>
 <path d="M34 56 q0-14 14-14 h76 q14 0 14 14 v6 H34z" fill="url(#wf)" opacity=".9"/>
 <rect x="96" y="64" width="46" height="30" rx="10" fill="#6d4027" stroke="#c48d5f" stroke-width="2"/><circle cx="112" cy="79" r="5" fill="url(#wk)"/>
 <path d="M40 48 h92" stroke="#e8c39a" stroke-width="1.5" stroke-dasharray="3 3" opacity=".7"/>
 <path d="M38 110 h96" stroke="#e8c39a" stroke-width="1.5" stroke-dasharray="3 3" opacity=".5"/>
 <path d="M26 84 v-10 a14 14 0 0 1 28 0 v10" fill="none" stroke="url(#wk)" stroke-width="7"/>
 <rect x="18" y="82" width="44" height="38" rx="8" fill="url(#wk)" stroke="#a87412" stroke-width="1.5"/>
 <circle cx="40" cy="98" r="5" fill="#6b4a0c"/><rect x="38" y="100" width="4" height="10" rx="2" fill="#6b4a0c"/></svg>`;
function xGreet(t, first) {  // главная XUPING: «Salom, Имя! 👋», «Shaxsiy hamyon», кошелёк справа; ниже — строка «Hamyon» со статусом и кэшбэком
  const sub = {uz: "Shaxsiy hamyon", ru: "Личный кошелёк", en: "Personal wallet"}[lang] || "Shaxsiy hamyon";
  const st = {uz: "Hamyon holati", ru: "Статус кошелька", en: "Wallet status"}[lang] || "Hamyon holati";
  return `<div class="xgr"><div class="xg-l"><div class="xg-nm"><span class="xg-t">${esc(t.hi.replace("{n}", first || D.name || ""))}</span>&nbsp;<span class="xg-w">👋</span></div>
    <div class="xg-s">${sub}</div></div><div class="xg-r">${WALLET3D}<span class="xg-chip">${WALLET} Hamyon</span></div></div>
   ${D.tier || D.cashback ? `<div class="card xg-st"><div class="xg-ic">${WALLET}</div><div class="xg-tt"><b>Hamyon</b><span>${st}</span></div>
    <div class="xg-pl">${D.tier ? `<span class="tier t-${D.tier.key}" data-goxt="tier">${D.tier.emoji} ${esc(D.tier.title)}</span>` : ""}
    ${D.cashback ? `<span class="xcb">💰 ${{uz: "Keshbek", ru: "Кэшбэк", en: "Cashback"}[lang] || "Keshbek"} ${String(D.cashback).replace(".", ",")}%</span>` : ""}</div></div>` : ""}`;
}
const XMON = {uz: ["Yan", "Fev", "Mar", "Apr", "May", "Iyun", "Iyul", "Avg", "Sen", "Okt", "Noy", "Dek"], ru: ["Янв", "Фев", "Мар", "Апр", "Май", "Июн", "Июл", "Авг", "Сен", "Окт", "Ноя", "Дек"]};
XMON.en = XMON.ru;
const XAN = {uz: {h: "Xaridlar tahlili", m: "Shu oy", vs: "o'tgan oyga nisbatan", avg: "O'rtacha chek", all: "Jami", n: "ta xarid", c: "so'm"},
  ru: {h: "Аналитика покупок", m: "Этот месяц", vs: "к прошлому месяцу", avg: "Средний чек", all: "Всего", n: "покупок", c: "сум"}};
XAN.en = XAN.ru;
function xStats(t) {  // главная XUPING: аналитика покупок — этот месяц, изменение к прошлому, средний чек, столбики за 6 месяцев
  const x = XAN[lang] || XAN.uz, mn = XMON[lang] || XMON.uz, M = D.months || [];
  if (!M.length) return "";
  const cur = M[M.length - 1], prev = M[M.length - 2] || {sum: 0}, mx = Math.max(1, ...M.map(v => v.sum));
  const ch = prev.sum > 0 ? Math.round((cur.sum - prev.sum) / prev.sum * 100) : null;
  const avg = D.count ? Math.round(D.total / D.count) : 0;
  const k = v => v >= 1e6 ? (v / 1e6).toFixed(v >= 1e7 ? 0 : 1).replace(".0", "").replace(".", ",") + (lang === "uz" ? " mln" : " млн") : v >= 1e3 ? Math.round(v / 1e3) + (lang === "uz" ? " ming" : " тыс") : String(v);
  return `<div class="card xan" data-goxt="buy"><div class="xan-h"><span>📊 ${x.h}</span><span class="xan-ar">›</span></div>
    <div class="xan-cap">${x.m}</div><div class="xan-num">${m(cur.sum)} <small>${x.c}</small></div>
    <div class="xan-sub">${cur.n} ${x.n}${ch === null ? "" : ` · <b class="${ch >= 0 ? "up" : "dn"}">${ch >= 0 ? "▲" : "▼"} ${Math.abs(ch)}%</b> ${x.vs}`}</div>
    <div class="xan-bars">${M.map((v, i) => `<div class="xb${i === M.length - 1 ? " on" : ""}"><em>${v.sum ? k(v.sum) : ""}</em><i style="height:${v.sum ? Math.max(6, Math.round(v.sum / mx * 100)) : 3}%"></i><span>${mn[+v.m.slice(5) - 1]}</span></div>`).join("")}</div>
    <div class="xan-ft"><div><span>${x.all}</span><b>${m(D.total)} ${x.c}</b><span>${D.count} ${x.n}</span></div><div><span>${x.avg}</span><b>${m(avg)} ${x.c}</b></div></div></div>`;
}
function xCard(t) {  // карта баллов XUPING — как настоящая золотая карта: логотип, чип, бесконтакт, номер (последние цифры телефона), владелец
  const n = m(D.points), fs = n.length <= 7 ? 34 : n.length <= 10 ? 29 : 25, g = XGC[lang] || XGC.uz;
  const last = String(D.phone || "").replace(/\D/g, "").slice(-4) || "0000";
  const yrs = (D.sales || []).map(x => String(x.date || "").slice(-4)).filter(y => /^\d{4}$/.test(y)).sort();
  const nfc = '<svg class="gnfc" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M8 8.5a5 5 0 0 1 0 7"/><path d="M11.5 6a8.5 8.5 0 0 1 0 12"/><path d="M15 3.5a12 12 0 0 1 0 17"/></svg>';
  return `<div class="xgcard" data-v="bonus"><i class="gsh"></i><div class="gin">
    <div class="grow gsp"><div class="glogo"></div>${nfc}</div>
    <div class="grow"><div class="gchip"></div><div style="min-width:0"><div class="gpts">${t.pts}</div><div class="gnum" style="font-size:${fs}px">${n}<small>${t.cur}</small></div></div></div>
    ${D.frozen ? `<div class="gfz">❄︎ ${m(D.frozen)} ${t.frz} · ${t.till} ${D.frozen_until}</div>` : `<div class="gpan">••••&nbsp;&nbsp;••••&nbsp;&nbsp;••••&nbsp;&nbsp;${last}</div>`}
    <div class="grow gsp gend"><div style="min-width:0"><div class="glab">${g[0]}</div><div class="ghold">${esc(D.name || "")}</div></div>
     ${yrs.length ? `<div style="text-align:right"><div class="glab">${g[1]}</div><div class="ghold">${yrs[0]}</div></div>` : `<div class="gmore">${t.more} ›</div>`}</div></div></div>`;
}
function xpAva() {
  const ini = '<div class="ini lg"><img src="/static/radi-erp-logo.png" alt="RADI"></div>';
  return (D.ava_v ? `<img src="/avatar/${D.uid}.jpg?v=${D.ava_v}" onerror="this.outerHTML=this.dataset.f" data-f='${ini}'>` : ini)
    + (D.tier ? `<div class="tb">${D.tier.emoji}</div>` : "");
}
function toast(m) { const d = document.createElement("div"); d.className = "toast"; d.textContent = m; document.body.appendChild(d); setTimeout(() => d.remove(), 3200); }
// Канал, Квитанции, Новости — как в XUPING Bonus
const XUP = {uz: ["Statusingizni oshiring", "Keshbek, mahsulot almashtirish, shaxsiy menejer va nasiyaga sotish — qanday olishni bilib oling"],
  ru: ["Повысьте свой статус", "Кэшбэк, обмен продукции, личный менеджер и рассрочка — узнайте, как получить"]};
XUP.en = XUP.ru;
function xpUp() {  // главная XUPING: «🚀 Statusingizni oshiring» — Bronza и Plus, нажатие — вкладка статуса
  const k = D.tier && D.tier.key;
  if (k !== "bronza" && k !== "plus") return "";
  const x = XUP[lang] || XUP.uz, ki = {bronza: 0, plus: 1}[k];
  return `<div class="xupc" id="xup2"><i class="xsh"></i><div class="xu-r">🚀</div><div class="xu-b"><div class="xu-t">${x[0]}</div><div class="xu-s">${x[1]}</div>
    <div class="xu-p">${["Bronza", "Plus", "Silver"].map((l, i) => `<b class="q${i}${i === ki ? " on" : ""}">${l}</b>`).join("<i></i>")}</div></div><div class="xu-a">›</div></div>`;
}
function xpExtra(t) {
  return (D.channel ? `<div class="card lnk" id="xp-ch"><div class="fi">📢</div><div style="min-width:0"><b>${t.ch}</b><span>${t.ch_s}</span></div><div class="ar">›</div></div>` : "")
    // RADI Invest: раздел «Инвестиции» — только клиентам, кому руководитель включил (экран инвестиций в основном кабинете)
    + (D.invest && !XP ? `<div class="card lnk" id="xp-inv"><div class="fi">💼</div><div style="min-width:0"><b>${t.inv}</b><span>${t.inv_s}</span></div><div class="ar">›</div></div>` : "")
    + `<div class="card lnk" data-v="rc"><div class="fi">🧾</div><div style="min-width:0"><b>${t.rc}</b><span>${D.receipts ? D.receipts + " " + t.rc_n : t.rc_s}</span></div><div class="ar">›</div></div>`;
}
function xpNews(t) {
  const n = D.news || [];
  return `<div class="card" style="margin-top:12px"><div class="nh">${t.nw}</div>${n.length ? n.map(x => `<div class="nw">${esc(x.text)}<i>${esc(x.date)}</i></div>`).join("")
    : `<div class="e" style="padding:24px 10px">${t.nw_e}</div>`}</div>`;
}
let RC = null;
function renderRc(t) {
  if (!RC) { post("/api/receipts", {}).then(r => r.json()).then(r => { RC = r.items || []; if (view === "rc") render(); }).catch(() => { RC = []; if (view === "rc") render(); }); }
  const dt = d => d.slice(8, 10) + "." + d.slice(5, 7) + "." + d.slice(0, 4) + " " + d.slice(11, 16);
  return `<button class="back" id="bk">‹ ${t.back}</button><div class="pg">🧾 ${t.rc}</div>
   ${!RC ? '<div class="e">⏳</div>' : RC.length ? `<div class="rcg">${RC.map((x, i) => `<button data-rc="${i}"><img src="${esc(x.url)}" loading="lazy" alt="">
     <div>📅 ${dt(x.date)}${x.note ? "<br>💬 " + esc(x.note) : ""}</div></button>`).join("")}</div>` : `<div class="card e" style="padding:30px 10px">${t.rc_e}</div>`}`;
}
async function openChannel() {
  haptic();
  try {
    const r = await (await post("/api/client_channel", {})).json();
    if (r.link) { if (r.msg) toast(r.msg); setTimeout(() => open(r.link), 500); }
    else if (r.status === "no_purchase") chNoBuy(r);  // заметное окно + «Написать менеджеру» (XUPING Bonus)
    else toast(r.msg || "—");
  } catch (e) { toast("⚠️"); }
}
function chNoBuy(r) {
  const [head, ...rest] = String(r.msg || "").replace(/^📢\s*/, "").split(". ");
  const w = document.createElement("div");
  w.style.cssText = "position:fixed;inset:0;z-index:99;background:rgba(0,0,0,.6);display:flex;align-items:flex-end;justify-content:center";
  w.innerHTML = `<div style="width:100%;max-width:520px;background:#1b1530;color:#fff;border-radius:22px 22px 0 0;padding:22px 18px calc(18px + env(safe-area-inset-bottom));text-align:center;font-family:inherit">
    <div style="font-size:54px;line-height:1">📢</div>
    <div style="font-size:19px;font-weight:800;margin:12px 0 6px">${esc(head)}${rest.length ? "." : ""}</div>
    <div style="font-size:15px;line-height:1.45;opacity:.85">${esc(rest.join(". "))}</div>
    ${r.mgr && r.mgr.url ? `<button id="ch-mgr" style="width:100%;margin-top:18px;padding:15px;border:0;border-radius:14px;font:700 16px inherit;color:#fff;background:linear-gradient(135deg,#a07cff,#6d3df0)">${esc(r.mgr_btn || "✍️")}</button>
      <div style="font-size:12.5px;opacity:.6;margin-top:6px">👤 ${esc(r.mgr.name)}</div>` : ""}
    <button id="ch-close" style="width:100%;margin-top:10px;padding:13px;border:0;border-radius:14px;font:600 15px inherit;color:#fff;background:rgba(255,255,255,.1)">${esc(r.close || "OK")}</button></div>`;
  document.body.appendChild(w);
  const close = () => w.remove();
  w.onclick = ev => { if (ev.target === w) close(); };
  w.querySelector("#ch-close").onclick = close;
  const m = w.querySelector("#ch-mgr");
  if (m) m.onclick = () => { close(); open(r.mgr.url); };
}
// XUPING Bonus: вместо слайдов — «Стать Silver» (только Bronza), как в старом кабинете
// XUPING Hamyon: 4 вкладки внизу — Asosiy · статус (Bronza / Plus / Silver) · Investitsiya · Profil
let xtab = "home";
const XT = {uz: ["Asosiy", "Investitsiya", "Profil", "Sizning statusingiz", "Imkoniyatlar", "Bonus ballar har xariddan", "Katalog — Bronza bo'limi",
  "Katalog — Silver bo'limi", "Yopiq kanal", "Barcha Silver imkoniyatlari", "Tez orada ochiladi", "Bo'lim ochilganda sizga xabar beramiz", "Ochish", "Til", "Telefon",
  "Statusni obuna orqali olasiz", "Chiqish — botdagi «🚪 Chiqish» tugmasi"],
  ru: ["Главная", "Инвестиции", "Профиль", "Ваш статус", "Возможности", "Бонусы с каждой покупки", "Каталог — раздел Bronza",
  "Каталог — раздел Silver", "Закрытый канал", "Все возможности Silver", "Скоро откроется", "Когда раздел откроется, мы вам сообщим", "Открыть", "Язык", "Телефон",
  "Статус даётся по подписке", "Выйти — кнопка «🚪 Выход» в боте"],
  en: ["Home", "Invest", "Profile", "Your status", "Benefits", "Bonus points on every purchase", "Catalog — Bronza section",
  "Catalog — Silver section", "Private channel", "All Silver benefits", "Opening soon", "We will let you know when it opens", "Open", "Language", "Phone",
  "Status comes with a subscription", "Log out — the «🚪 Log out» button in the bot"]};
const xt = i => (XT[lang] || XT.uz)[i];
const XNI = {home: `<svg viewBox="0 0 24 24"><path d="M3 10.5 12 3l9 7.5V20a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z"/></svg>`,
  buy: `<svg viewBox="0 0 24 24"><path d="M5 8h14l-1.2 11.2a2 2 0 0 1-2 1.8H8.2a2 2 0 0 1-2-1.8z"/><path d="M9 8V6a3 3 0 0 1 6 0v2"/></svg>`,
  inv: `<svg viewBox="0 0 24 24"><rect x="3" y="7" width="18" height="13" rx="2"/><path d="M8 7V5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M3 13h18"/></svg>`,
  prof: `<svg viewBox="0 0 24 24"><circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 4-6 8-6s8 2 8 6"/></svg>`};
function xNav(t) {
  const tr = D.tier || {key: "bronza", emoji: "🥉", title: "Bronza"};
  const it = (k, ic, tx) => `<button data-xt="${k}" class="${xtab === k ? "on" : ""}"><i>${ic}</i><span>${esc(tx)}</span></button>`;
  return `<nav class="xnav">${it("home", XNI.home, xt(0))}${it("tier", `<b class="xe">${tr.emoji}</b>`, tr.title)}${it("buy", XNI.buy, t.buys)}${it("prof", XNI.prof, xt(2))}</nav>`;
}
function bindNav() {
  document.querySelectorAll("[data-xt]").forEach(b => b.onclick = () => { if (b.dataset.xt === xtab) return; haptic(); xtab = b.dataset.xt; render(); window.scrollTo(0, 0); });
  document.querySelectorAll("[data-goxt]").forEach(b => b.onclick = e => { e.stopPropagation(); haptic(); xtab = b.dataset.goxt; render(); window.scrollTo(0, 0); });
}
// Вкладка статуса — инфо-страница: статус клиента, сравнение уровней, вопросы и ответы, менеджер, кнопка
const XT3 = [  // таблица статусов от руководителя: Bronza · Plus · Silver (1 — есть, 0 — нет, иначе текст)
  ["🛍", "Minimal xarid 500 000", "Мин. покупка 500 000", [1, 0, 0]],
  ["🚀", "Statusga o'tish", "Доступ к повышению", ["0", "1 mln", "15 mln"]],
  ["🔁", "Mahsulot almashtirish", "Обмен продукции", [0, 1, 1]],
  ["🔥", "Super chegirmalar", "Супер скидки", [0, 1, 1]],
  ["💰", "Keshbek", "Кэшбэк", [0, "30%", "3%"]],
  ["⚡", "Tezkor javob", "Быстрый ответ", [0, 1, 1]],
  ["🏷", "Super past narx", "Супер низкая цена", [0, 0, 1]],
  ["👤", "Shaxsiy menejer", "Личный менеджер", [0, 0, 1]],
  ["🎓", "«XUPING 1000» kursi", "Курс «XUPING 1000»", [0, 0, 1]],
  ["💳", "Nasiyaga sotish", "Продажа в рассрочку", [0, 0, 1]]];
const XL = {
 uz: {your: "Sizning statusingiz", what: "Statuslar nima beradi?", faq: "Ko'p beriladigan savollar", lv: ["Bronza", "Plus", "Silver"], sum: "so'm",
  q: [["Status nima?", "Status — XUPING mijozi darajasi: Bronza, Plus yoki Silver. Daraja qancha yuqori bo'lsa, shuncha ko'p imkoniyat."],
   ["Statusni qanday oshirish mumkin?", "Xaridlaringiz jami 1 mln so'mga yetsa — Plus, 15 mln so'mga yetsa — Silver darajasiga o'tish imkoniyati ochiladi."],
   ["Keshbek nima?", "Har xariddan summaning bir qismi bonus ball bo'lib qaytadi. Ballarni keyingi xaridda ishlatish mumkin."],
   ["Nega Silver'da keshbek kamroq?", "Silver mijozlari uchun narxlar eng past — chegirma narxning o'zida. Shuning uchun keshbek 3%."],
   ["Mahsulot almashtirish qanday ishlaydi?", "Plus va Silver mijozlari xarid qilingan mahsulotni almashtirishi mumkin — shartlarni menejeringizdan so'rang."],
   ["Nasiyaga sotish kimga mumkin?", "Nasiyaga sotish — Silver mijozlari uchun."],
   ["«XUPING 1000» kursi nima?", "Silver mijozlari uchun maxsus kurs — batafsil menejeringiz aytib beradi."]],
  mgrq: "Savol bormi? Menejeringizga yozing", up: "Statusni oshirish"},
 ru: {your: "Ваш статус", what: "Что дают статусы?", faq: "Частые вопросы", lv: ["Bronza", "Plus", "Silver"], sum: "сум",
  q: [["Что такое статус?", "Статус — уровень клиента XUPING: Bronza, Plus или Silver. Чем выше уровень, тем больше возможностей."],
   ["Как повысить статус?", "Когда сумма ваших покупок достигнет 1 млн сум — откроется переход на Plus, 15 млн сум — на Silver."],
   ["Что такое кэшбэк?", "С каждой покупки часть суммы возвращается бонусными баллами. Баллы можно потратить на следующую покупку."],
   ["Почему у Silver кэшбэк меньше?", "Для Silver самые низкие цены — скидка уже в цене. Поэтому кэшбэк 3%."],
   ["Как работает обмен продукции?", "Клиенты Plus и Silver могут обменять купленное изделие — условия уточните у менеджера."],
   ["Кому доступна рассрочка?", "Продажа в рассрочку — для клиентов Silver."],
   ["Что такое курс «XUPING 1000»?", "Специальный курс для клиентов Silver — подробнее расскажет менеджер."]],
  mgrq: "Остались вопросы? Напишите менеджеру", up: "Повысить статус"}};
XL.en = XL.ru;
function xTier(t) {
  const tr = D.tier || {key: "bronza", emoji: "🥉", title: "Bronza"}, k = tr.key, x = XL[lang] || XL.uz, ki = {bronza: 0, plus: 1, silver: 2}[k];
  const li = lang === "uz" ? 1 : 2;
  const cell = v => v === 1 ? '<i class="yes">✓</i>' : v === 0 ? '<i class="no">✕</i>' : `<i class="tx">${esc(lang === "ru" ? String(v).replace("mln", "млн") : v)}</i>`;
  return `<div class="xscard t-${k}"><i class="xsh"></i>
     <div class="xc-top"><span class="xc-brand">XUPING</span>
       ${D.cashback ? `<span class="xc-cb">${{uz: "Keshbek", ru: "Кэшбэк", en: "Cashback"}[lang] || "Keshbek"} ${String(D.cashback).replace(".", ",")}%</span>` : ""}</div>
     <div class="xc-bot"><div class="xc-cap">${x.your}</div><div class="xc-name">${esc(tr.title)}</div></div></div>
   <div class="sec">${x.what}</div>
   <div class="card xcmp"><div class="xcr xchd"><span></span>${x.lv.map((l, i) => `<b class="${i === ki ? "on" : ""} l${i}">${l}</b>`).join("")}</div>
     ${XT3.map(r => `<div class="xcr"><span><em>${r[0]}</em>${r[li]}</span>${r[3].map((v, i) => `<div class="${i === ki ? "on" : ""}">${cell(v)}</div>`).join("")}</div>`).join("")}</div>
   ${D.up_url ? `<button class="xup" id="xup">🚀 ${x.up}</button>` : ""}
   <div class="sec">${x.faq}</div>
   <div class="card xfaq">${x.q.map(([q, a]) => `<details><summary>${q}</summary><div>${a}</div></details>`).join("")}</div>
   ${D.manager ? `<div class="cap" style="margin:16px 4px 8px">${x.mgrq}</div><div class="card mgr"><div class="av">${esc((D.manager.name || "?").trim().slice(0, 1).toUpperCase())}</div>
     <div class="mt"><b>${esc(D.manager.name)}</b><span>${esc(D.manager.role)}</span></div><button id="mgr-w">✍️ ${t.write}</button></div>` : ""}
   ${D.channel ? `<div class="card lnk" id="xp-ch"><div class="fi">📢</div><div style="min-width:0"><b>${t.ch}</b><span>${t.ch_s}</span></div><div class="ar">›</div></div>` : ""}`;
}
function xBuy(t) {  // «Xaridlar»: статистика сразу, ниже — раздел «Bo'lib to'lash», ещё ниже — все покупки
  const ia = D.inst.reduce((a, x) => a + x.a, 0);
  return `<div class="pg">${t.buys}</div>
   <div class="g2"><div class="card"><div class="ic">${I.bag}</div><div class="cap">${t.total}</div><div class="num">${m(D.total)}</div><div class="mini">${t.cur} · ${D.count} ${t.n}</div></div>
    <div class="card"><div class="ic">${I.cal}</div><div class="cap">${t.month}</div><div class="num">${m(D.month)}</div><div class="mini">${D.month_count ? t.cur + " · " + D.month_count + " " + t.n : t.none_m}</div></div></div>
   <div class="card lnk" data-v="inst"><div class="fi xin">💳</div><div style="min-width:0"><b>${t.inst}</b>
     <span>${D.inst.length ? m(ia) + " " + t.cur + " · " + D.inst.length + " " + pl(D.inst.length, t.contracts) : t.instH}</span></div><div class="ar">›</div></div>
   ${buyList(t)}`;
}
function renderBuys(t) {
  return `<button class="back" id="bk">‹ ${t.back}</button><div class="pg">${t.buys}</div>
   <div class="g2"><div class="card"><div class="ic">${I.bag}</div><div class="cap">${t.total}</div><div class="num">${m(D.total)}</div><div class="mini">${t.cur} · ${D.count} ${t.n}</div></div>
    <div class="card"><div class="ic">${I.cal}</div><div class="cap">${t.month}</div><div class="num">${m(D.month)}</div><div class="mini">${D.month_count ? t.cur + " · " + D.month_count + " " + t.n : t.none_m}</div></div></div>
   ${buyList(t)}`;
}
function xInv(t) {
  if (D.invest) return `<div class="card lnk" id="xp-inv"><div class="fi">💼</div><div style="min-width:0"><b>${t.inv}</b><span>${t.inv_s}</span></div><div class="ar">›</div></div>`;
  return `<div class="card lnk xlk"><div class="fi">💼</div><div style="min-width:0"><b>${t.inv}</b><span>🔒 ${xt(10)} ⏳</span></div></div>`;
}
function xProf(t) {
  return `<div class="hdr"><div class="ava ${D.tier ? D.tier.key : ""}">${xpAva()}</div>
    <div style="min-width:0"><div class="nm">${esc(D.name || "")}</div><div class="ph">${esc(D.phone)}</div><div class="bd">${I.cake}${t.bd}: ${esc(D.birth)}</div></div></div>
   <div class="cap" style="margin:4px 4px 8px">🌐 ${xt(13)}</div>
   <div class="seg xpl">${["uz", "ru", "en"].map(k => `<button data-l="${k}" class="${k === lang ? "on" : ""}">${{uz: "🇺🇿 ", ru: "🇷🇺 ", en: "🇬🇧 "}[k]}${k.toUpperCase()}</button>`).join("")}</div>
   ${xInv(t)}
   <div class="e" style="padding:10px">${xt(16)}</div>`;
}
function bindTab(t) {
  const A = document.getElementById("app");
  A.querySelectorAll("[data-v]").forEach(b => b.onclick = () => go(b.dataset.v));
  A.querySelectorAll("[data-u]").forEach(b => b.onclick = () => open(b.dataset.u));
  const inv = document.getElementById("xp-inv"); if (inv) inv.onclick = () => location.href = "/?inv=1" + location.hash;
  if (document.getElementById("mgr-w")) document.getElementById("mgr-w").onclick = () => open(D.manager.url);
  A.querySelectorAll("[data-l]").forEach(b => b.onclick = () => { if (b.dataset.l === lang) return; haptic(); lang = b.dataset.l; render(); post("/api/erptest/lang", {lang}); });
  if (document.getElementById("xp-ch")) document.getElementById("xp-ch").onclick = openChannel;
  if (document.getElementById("su")) document.getElementById("su").onclick = () => { haptic(); if (D.upgrade) open(D.upgrade); };
  if (document.getElementById("xup2")) document.getElementById("xup2").onclick = () => { haptic(); xtab = "tier"; render(); window.scrollTo(0, 0); };
  if (document.getElementById("xup")) document.getElementById("xup").onclick = () => { haptic(); open(D.up_url); };
}
function silverUp(t) {
  if (!("upgrade" in D)) return "";
  const s = t.su;
  return `<div class="su ${D.upgrade ? "tap" : "su-off"}" id="su"><div class="su-top"><div class="su-m">🥈</div>
    <div style="flex:1;min-width:0"><div class="su-k">${s[0]}</div><div class="su-t">${s[1]} ✨</div></div></div>
    <div class="su-p"><span>🏷 ${s[2]}</span><span>👤 ${s[3]}</span><span>🔒 ${s[4]}</span></div>
    <div class="su-c">${D.upgrade ? "🥈 " + s[5] + " →" : s[6] + " ⏳"}</div></div>`;
}
let view = null, bTab = "act", mainY = 0;
function go(v) { haptic(); if (!view) mainY = window.scrollY; view = v; render(); window.scrollTo(0, 0);
  try { tg.BackButton.show(); } catch (e) {} }
function back() { if (view === "ex" && ctSale) { view = "ct"; render(); window.scrollTo(0, 0); return; }
  if ((view === "ex" || view === "ct") && D.inst && D.inst.length) { view = "inst"; ctSale = 0; render(); window.scrollTo(0, 0); return; } view = null; render(); window.scrollTo(0, mainY); try { tg.BackButton.hide(); } catch (e) {} }
if (tg) try { tg.BackButton.onClick(back); } catch (e) {}
const byDay = (list, row) => { const g = []; list.forEach(x => { const last = g[g.length - 1]; if (last && last.d === x.d) last.items.push(x); else g.push({d: x.d, items: [x]}); });
  return g.map(x => `<div class="dh">${x.d}</div><div class="card list">${x.items.map(row).join("")}</div>`).join(""); };
function renderBonus(t) {
  const frzSum = (D.frz || []).reduce((a, x) => a + x.a, 0), act = bTab === "act";
  return `<button class="back" id="bk">‹ ${t.back}</button><div class="pg">${t.pts}</div>
   <div class="seg" style="margin:0 0 14px"><button data-bt="act" class="${act ? "on" : ""}">${t.act} · ${m(D.points)}</button><button data-bt="frz" class="${act ? "" : "on"}">❄︎ ${t.frzT} · ${m(frzSum)}</button></div>
   ${act ? `<div class="card bonus${XP ? " xs" : ""}"><div class="ic">${I.gift}</div>${XP ? '<div class="xl"></div>' : ""}<div class="cap">${t.act}</div><div class="num">${m(D.points)} <small>${t.cur}</small></div><div class="mini">${t.actH}</div></div>
     ${D.loy.length ? byDay(D.loy, x => `<div class="row" style="cursor:default"><div class="rt"><b>${t["k_" + x.k] || x.k}</b><div>${x.t}${x.s ? " · " + t.sale + " №" + x.s : ""}</div></div>
       <div class="am ${x.a < 0 ? "neg" : "pos"}">${x.a > 0 ? "+" : "−"}${m(Math.abs(x.a))}</div></div>`) : `<div class="card e" style="padding:30px 10px">${t.noh}</div>`}`
   : `<div class="card bonus frzc${XP ? " xs" : ""}"><div class="ic">❄︎</div>${XP ? '<div class="xl"></div>' : ""}<div class="cap">${XP ? "❄︎ " : ""}${t.frzT}</div><div class="num">${m(frzSum)} <small>${t.cur}</small></div><div class="mini">${t.frzH}</div></div>
     ${D.frz.length ? `<div class="card list">${D.frz.map(x => `<div class="row" style="cursor:default"><div class="rt"><b>${x.c ? t.contract + " №" + esc(x.c) : t.sale + " №" + x.s}${x.d ? " · " + x.d : ""}</b><div>❄︎ ${t.till} ${x.u}</div></div>
       <div class="am">${m(x.a)}</div></div>`).join("")}</div>` : `<div class="card e" style="padding:30px 10px">${t.nofrz}</div>`}`}`;
}
function renderDebt(t) {
  return `<button class="back" id="bk">‹ ${t.back}</button><div class="pg">${t.debt}</div>
   <div class="card debt"><div class="ic">${I.bill}</div><div class="cap">${t.debt}</div><div class="num">${m(D.debt)} <small>${t.cur}</small></div>
    ${D.debts.length ? `<div class="mini">${t.dact}</div><div class="dl">${D.debts.map(x => `<div class="dr ${x.overdue ? "late" : ""}"><div class="dt"><b>№${x.sale_id} · ${x.date}</b>
      <span>${t.due} ${x.due}${x.overdue ? " · " + t.late : ""}</span></div><div class="da"><b>${m(x.left)}</b><span>${t.of.replace("{a}", m(x.amount))}</span></div></div>`).join("")}</div>` : `<div class="mini">${t.nodebt}</div>`}</div>
   <div class="sec">${t.byday}</div>
   ${D.dhist.length ? byDay(D.dhist, x => `<div class="row" style="cursor:default"><div class="rt"><b>${x.k === "buy" ? t.d_buy : t.d_pay}</b><div>${x.t} · ${t.sale} №${x.s}</div></div>
     <div class="am ${x.k === "buy" ? "neg" : "pos"}">${x.k === "buy" ? "+" : "−"}${m(x.a)}</div></div>`) : `<div class="card e" style="padding:30px 10px">${t.noh}</div>`}`;
}
function renderInst(t) {
  const sum = D.inst.reduce((a, x) => a + x.a, 0);
  return `<button class="back" id="bk">‹ ${t.back}</button><div class="pg">${t.inst}</div>
   <div class="card bonus icard"><div class="ic">📄</div><div class="cap">${t.inst}</div><div class="num">${m(sum)} <small>${t.cur}</small></div>
    <div class="mini">${D.inst.length} ${pl(D.inst.length, t.contracts)} · ${t.instH}</div></div>
   <div class="card list">${D.inst.map(x => `<div class="row" ${x.nv ? `data-ct="${x.s}"` : 'style="cursor:default"'}><div class="rt">
     <b>${x.c ? t.contract + " №" + esc(x.c) : t.sale + " №" + x.s}</b><div>${x.d} · ${esc(x.p)}</div>
     ${x.nv ? `<span class="tag ${x.ag ? "agok" : "agno"}">${x.ag ? CTL().agOk : "📝 " + CTL().agNeed}</span><br>` : ""}
     ${x.b ? `<span class="tag">${x.fz ? "❄︎ " + m(x.b) + " · " + t.till + " " + x.u : x.got ? "✅ " + t.b_got + " · " + m(x.b) : "🎁 +" + m(x.b) + (x.rel ? " · " + t.b_pts : "")}</span>` : x.got ? `<span class="tag">✅ ${t.b_got}</span>` : ""}
     ${x.nv ? "" : exTag(t, x)}</div>
     <div class="am">${m(x.a)}${x.nv ? '<div class="ar" style="text-align:right;opacity:.45">›</div>' : ""}</div></div>`).join("")}</div>`;
}
const CT = {
  uz: {info: "Ma'lumot", ex: "Almashtirish", bonus: "Bonus", ag: "Rozilik", agFull: "Rozilik", agOk: "✅ Rozilik berilgan", agNeed: "Rozilik bering",
    sys: "Bo'lib to'lash tizimi", date: "Xarid sanasi", amt: "Bo'lib to'lash summasi", sale: "Xarid raqami", ctr: "Shartnoma raqami",
    exLeft: "Qolgan almashtirishlar", exTill: "Amal qiladi", exDays: "Almashtirish kunlari", exHow: "Almashtirish kuni shu yerda QR-kod oling va sotuvchiga ko'rsating. QR-kod faqat o'sha kuni amal qiladi.",
    bAmt: "Muzlatilgan bonus", bTill: "Muzdan chiqadi", bSt: "Holati", bFz: "❄︎ muzlatilgan", bGot: "✅ bonus olingan", bRel: "🎁 ballarga o'tdi", bNone: "Bu shartnoma bo'yicha bonus yo'q",
    bHow: "Muddat kelganda bonus o'zi ballarga aylanadi — ularni keyingi xaridlarda ishlatish mumkin.", load: "Yuklanmoqda…", at: "Rozilik berilgan"},
  ru: {info: "Инфо", ex: "Обмен", bonus: "Бонус", ag: "Соглашение", agFull: "Доп. соглашение", agOk: "✅ Соглашение подписано", agNeed: "Подпишите соглашение",
    sys: "Система рассрочки", date: "Дата покупки", amt: "Сумма рассрочки", sale: "Номер покупки", ctr: "Номер договора",
    exLeft: "Осталось обменов", exTill: "Действуют до", exDays: "Дни обмена", exHow: "В день обмена получите здесь QR-код и покажите продавцу. QR-код действует только в этот день.",
    bAmt: "Замороженный бонус", bTill: "Разморозится", bSt: "Статус", bFz: "❄︎ заморожен", bGot: "✅ бонус получен", bRel: "🎁 перешёл в баллы", bNone: "По этому договору бонуса нет",
    bHow: "В срок бонус сам станет баллами — их можно потратить на следующие покупки.", load: "Загрузка…", at: "Согласие дано"}};
const CTL = () => CT[lang] || CT.ru;
let ctSale = 0, ctTab = "info";
const AGT = {};
function renderCt(t) {
  const x = (D.inst || []).find(i => i.s === ctSale), c = CTL();
  if (!x) return `<button class="back" id="bk">‹ ${t.back}</button><div class="card e">—</div>`;
  const kv = (k, v) => `<div class="row" style="cursor:default"><div class="rt"><div>${k}</div></div><div class="am" style="font-size:15px">${v}</div></div>`;
  const tabs = [["info", "ℹ️ " + c.info], ["ex", "🔁 " + c.ex], ["bonus", "🎁 " + c.bonus], ["ag", "📝 " + c.ag]];
  let body = "";
  if (ctTab === "info") body = `<div class="card list">${kv(c.ctr, x.c ? "№" + esc(x.c) : "—")}${kv(c.sys, esc(x.p) || "—")}${kv(c.date, x.d)}${kv(c.amt, m(x.a) + " " + t.cur)}${kv(c.sale, "№" + x.s)}</div>
    <button class="card lnk agbtn ${x.ag ? "ok" : ""}" data-ctt="ag"><div class="fi">📝</div><div style="min-width:0"><b>${c.agFull}</b><span>${x.ag ? c.agOk : c.agNeed}</span></div><div class="ar">›</div></button>`;
  if (ctTab === "ex") body = `<div class="card list">${kv(c.exLeft, x.xt ? x.xl + " / " + x.xt : "—")}${x.xu ? kv(c.exTill, x.xu) : ""}${D.exch ? kv(c.exDays, exDays(t)) : ""}</div>
    <div class="card" style="padding:14px 16px">${exTag(t, x).replace("<br>", "")}<div class="mini" style="margin-top:10px">${c.exHow}</div></div>`;
  if (ctTab === "bonus") body = x.b ? `<div class="card list">${kv(c.bAmt, m(x.b) + " " + t.cur)}${x.u ? kv(c.bTill, x.u) : ""}${kv(c.bSt, x.fz ? c.bFz : x.got ? c.bGot : x.rel ? c.bRel : "—")}</div>
    <div class="card mini" style="padding:14px 16px">${c.bHow}</div>` : `<div class="card e" style="padding:30px 10px">${x.got ? c.bGot : c.bNone}</div>`;
  if (ctTab === "ag") { const a = AGT[x.s + ":" + lang];
    if (!a) { loadAg(x.s); body = `<div class="card e" style="padding:30px 10px">${c.load}</div>`; }
    else body = `<div class="card agdoc"><h3>${esc(a.title)}</h3><div class="aghead">${a.head.map(esc).join("<br>")}</div>
      ${a.sections.map(([h, ps]) => `<h4>${esc(h)}</h4>${ps.map(p => `<p>${esc(p)}</p>`).join("")}`).join("")}</div>
      ${a.accepted_at ? `<div class="card agdone">${esc(a.done)}<span>${c.at}: ${esc(a.accepted_at)}</span></div>`
      : `<div class="card agchk">${a.checks.map((k, i) => `<label><input type="checkbox" data-agc="${i}"><span>${esc(k)}</span></label>`).join("")}
         <button class="agok-btn" id="ag-ok" disabled>${esc(a.btn)}</button><div class="mini" id="ag-need">${esc(a.need)}</div></div>`}`; }
  return `<button class="back" id="bk">‹ ${t.back}</button><div class="pg">${x.c ? t.contract + " №" + esc(x.c) : t.sale + " №" + x.s}</div>
    <div class="seg ctseg">${tabs.map(([k, n]) => `<button data-ctt="${k}" class="${k === ctTab ? "on" : ""}">${n}</button>`).join("")}</div>${body}`;
}
async function loadAg(sid) {
  try { const r = await (await post("/api/erptest/agreement", {sale_id: sid, lang})).json(); if (r.ok) { AGT[sid + ":" + lang] = r; if (view === "ct" && ctSale === sid) render(); } } catch (e) { toast("⚠️"); }
}
async function acceptAg(sid) {
  const b = document.getElementById("ag-ok"); if (b) b.disabled = true; haptic();
  try { const r = await (await post("/api/erptest/agreement", {sale_id: sid, lang, accept: true})).json();
    if (r.ok && r.accepted_at) { AGT[sid + ":" + lang] = r; D.inst.forEach(i => { if (i.s === sid) i.ag = true; }); try { tg.HapticFeedback.notificationOccurred("success"); } catch (e) {} render(); window.scrollTo(0, document.body.scrollHeight); }
    else { toast("⚠️"); if (b) b.disabled = false; } } catch (e) { toast("⚠️"); if (b) b.disabled = false; }
}
const exDays = t => ((D.exch || {}).days || [4]).map(i => t.ex_dn[i]).join(t.ex_and);
let exSale = 0;
function exTag(t, x) {  // «🔁 Обмен» — кнопка внутри договора: QR в день обмена
  if (!D.exch) return "";
  const q = (D.exch.by || {})[x.s], on = q || (x.xl > 0 && D.exch.friday);
  const txt = q ? (q.done ? t.ex_done : "📱 " + t.ex_open) : x.xe ? "🔁 " + t.ex_exp : x.xt ? "🔁 " + t.ex_ct.replace("{l}", x.xl).replace("{t}", x.xt) + (x.xl ? (x.xu ? " · " + t.ex_till.replace("{d}", x.xu.slice(0, 5)) : "") + (D.exch.friday ? " · " + t.ex_get : " · " + exDays(t)) : "") : "🔁 " + t.ex_none;
  return `<br><button class="tag xbtn ${on ? "xon" : "xoff"}" data-xs="${x.s}" data-xl="${x.xl}">${txt}${on ? " ›" : ""}</button>`;
}
function renderEx(t) {
  const q = ((D.exch || {}).by || {})[exSale] || (D.exch || {}).today;
  if (!q) return `<button class="back" id="bk">‹ ${t.back}</button><div class="card e">—</div>`;
  return `<button class="back" id="bk">‹ ${t.back}</button><div class="pg">🔁 ${t.ex}</div>
   <div class="card" style="text-align:center"><div class="cap">${t.ex_n.replace("{n}", q.n).replace("{t}", q.total)}${q.c ? " · " + t.contract + " №" + esc(q.c) : ""}</div>
    ${q.done ? `<div style="font-size:20px;font-weight:700;margin:26px 0">${t.ex_done}</div>` : `<div class="exqr">${q.qr}</div>
    <div class="cap">${t.ex_code}</div><div style="font-size:30px;font-weight:800;letter-spacing:4px">${q.code.slice(0, 3)} ${q.code.slice(3)}</div>
    <div class="mini" style="margin-top:10px">${t.ex_qr} · ${t.ex_valid}</div>`}</div>`;
}
async function exClick(t, sid, xl) {
  const x = D.exch || {}; haptic(); exSale = sid;
  if ((x.by || {})[sid]) return go("ex");
  if (!xl) return toast(t.ex_no);
  if (!x.friday) return toast(t.ex_fri.replace("{d}", exDays(t)));
  const ok = await new Promise(res => { try { tg.showConfirm(t.ex_warn, res); } catch (e) { res(confirm(t.ex_warn)); } });
  if (!ok) return;
  try { const r = await (await post("/api/erptest/exch", {sale_id: sid})).json(); if (r.state) D.exch = r.state;
    if (r.ok && D.exch && (D.exch.by || {})[sid]) { D.inst.forEach(i => { if (i.s === sid) i.xl = Math.max(0, i.xl - 1); });
      (D.sales || []).forEach(i => { if (i.x && i.x.s === sid) i.x.xl = Math.max(0, i.x.xl - 1); }); go("ex"); } else toast(r.key === "friday" ? t.ex_fri.replace("{d}", exDays(t)) : t.ex_no); } catch (e) { toast("⚠️"); }
}
function render() {
  const t = L[lang] || L.uz, A = document.getElementById("app");
  if (view && D.linked) {
    A.innerHTML = `<div class="fade">${view === "bonus" ? renderBonus(t) : view === "inst" ? renderInst(t) : view === "ct" ? renderCt(t) : view === "rc" ? renderRc(t) : view === "buys" ? renderBuys(t) : view === "ex" ? renderEx(t) : renderDebt(t)}</div>`;
    document.getElementById("bk").onclick = back;
    A.querySelectorAll("[data-u]").forEach(b => b.onclick = () => open(b.dataset.u));
    A.querySelectorAll("[data-rc]").forEach(b => b.onclick = () => { const x = RC[+b.dataset.rc], v = document.createElement("div"); v.id = "rcv";
      v.innerHTML = `<img src="${esc(x.url)}" alt="">${x.note ? `<div>💬 ${esc(x.note)}</div>` : ""}<div>${t.rc_x}</div>`; v.onclick = () => v.remove(); document.body.appendChild(v); });
    A.querySelectorAll("[data-bt]").forEach(b => b.onclick = () => { haptic(); bTab = b.dataset.bt; render(); });
    A.querySelectorAll("[data-xs]").forEach(b => b.onclick = e => { e.stopPropagation(); exClick(t, +b.dataset.xs, +b.dataset.xl); });
    A.querySelectorAll("[data-ct]").forEach(b => b.onclick = () => { haptic(); ctSale = +b.dataset.ct; ctTab = "info"; view = "ct"; render(); window.scrollTo(0, 0); });
    A.querySelectorAll("[data-ctt]").forEach(b => b.onclick = () => { haptic(); ctTab = b.dataset.ctt; render(); window.scrollTo(0, 0); });
    const agc = A.querySelectorAll("[data-agc]");
    agc.forEach(i => i.onchange = () => { const all = [...agc].every(z => z.checked); document.getElementById("ag-ok").disabled = !all;
      document.getElementById("ag-need").style.visibility = all ? "hidden" : "visible"; });
    if (document.getElementById("ag-ok")) document.getElementById("ag-ok").onclick = () => acceptAg(ctSale);
    return;
  }
  if (!D.linked) { A.innerHTML = `<div class="fade">${slider(t)}<div class="e">${t.nolink}</div></div>`; bindSlider(); return; }
  if (XP && xtab !== "home") { A.innerHTML = `<div class="fade">${xtab === "tier" ? xTier(t) : xtab === "buy" ? xBuy(t) : xProf(t)}</div>${xNav(t)}`; bindNav(); bindTab(t); return; }
  const first = (D.name || "").trim().split(/\s+/)[0] || "";
  A.innerHTML = `<div class="fade">
   <div class="hdr"${XP ? ' style="display:none"' : ""}><div class="ava ${XP && D.tier ? D.tier.key : ""}">${XP ? xpAva() : '<img src="/static/radi-jewelry.jpg" alt="RADI jewelry">'}</div>
    <div style="min-width:0"><div class="hi">${esc(t.hi.replace("{n}", first))} 👋</div><div class="nm">${esc(D.name || "RADI")}</div>${D.tier || D.cashback ? `<div class="xtrow">${D.tier ? `<div class="tier t-${D.tier.key}" ${XP ? 'data-goxt="tier"' : ""}>${D.tier.emoji} ${esc(D.tier.title)}</div>` : ""}${D.cashback ? `<span class="xcb">💰 ${{uz: "Keshbek", ru: "Кэшбэк", en: "Cashback"}[lang] || "Keshbek"} ${String(D.cashback).replace(".", ",")}%</span>` : ""}</div>` : ""}
     <div class="ph">${esc(D.phone)}</div><div class="bd">${I.cake}${t.bd}: ${esc(D.birth)}</div>
     <div class="seg">${["uz", "ru", "en"].map(k => `<button data-l="${k}" class="${k === lang ? "on" : ""}">${XP ? {uz: "🇺🇿 ", ru: "🇷🇺 ", en: "🇬🇧 "}[k] : ""}${k.toUpperCase()}</button>`).join("")}</div></div></div>
   ${XP ? xGreet(t, first) : ""}
   ${XP ? "" : slider(t)}
   ${XP ? xCard(t) + xpUp() : `<div class="card bonus tap" data-v="bonus"><div class="ic">${I.gift}</div><div class="cap">${t.pts}</div>
    <div class="num">${m(D.points)} <small>${t.cur}</small></div>${D.frozen ? `<div class="mini">❄︎ ${m(D.frozen)} ${t.frz} · ${t.till} ${D.frozen_until}</div>` : ""}
    <div class="more">${t.more}<span>›</span></div></div>`}
   ${XP ? xStats(t) : ""}<div class="g2"${XP ? ' style="display:none"' : ""}><div class="card"><div class="ic">${I.bag}</div><div class="cap">${t.total}</div><div class="num">${m(D.total)}</div><div class="mini">${t.cur} · ${D.count} ${t.n}</div></div>
    <div class="card"><div class="ic">${I.cal}</div><div class="cap">${t.month}</div><div class="num">${m(D.month)}</div><div class="mini">${D.month_count ? t.cur + " · " + D.month_count + " " + t.n : t.none_m}</div></div></div>
   ${D.debt ? `<div class="card bonus dcard tap" data-v="debt"><div class="ic">${I.bill}</div><div class="cap">${t.debt}</div>
     <div class="num">${m(D.debt)} <small>${t.cur}</small></div>
     <div class="mini">${D.debts.length} ${pl(D.debts.length, t.dcount)}${D.debts.length ? " · " + t.nearest + " " + D.debts.map(x => x.due).sort((a, b) => a.split(".").reverse().join("").localeCompare(b.split(".").reverse().join("")))[0] : ""}</div>
     <div class="more">${t.more}<span>›</span></div></div>` : ""}
   ${D.inst.length && !XP ? `<div class="card bonus icard tap" data-v="inst"><div class="ic">📄</div><div class="cap">${t.inst}</div>
     <div class="num">${m(D.inst.reduce((a, x) => a + x.a, 0))} <small>${t.cur}</small></div>
     <div class="mini">${D.inst.length} ${pl(D.inst.length, t.contracts)}</div><div class="more">${t.more}<span>›</span></div></div>` : ""}
   ${D.manager && !XP ? `<div class="cap" style="margin:4px 4px 8px">${t.mgr}</div><div class="card mgr"><div class="av">${esc((D.manager.name || "?").trim().slice(0, 1).toUpperCase())}</div>
     <div class="mt"><b>${esc(D.manager.name)}</b><span>${esc(D.manager.role)}</span></div><button id="mgr-w">✍️ ${t.write}</button></div>` : ""}
   ${XP ? xpExtra(t) : ""}
   ${XP ? "" : buyList(t)}
   ${XP ? xpNews(t) : `<div class="ms">⚡ ${t.ms.replace("{ms}", D.ms)} · ${loadMs} ms</div>`}</div>${XP ? xNav(t) : ""}`;
  bindNav();
  bindMain(t);
}
function buyList(t) {
  return `<div class="sec">${t.buys}${D.count ? `<span>${D.count}</span>` : ""}</div>
   <div class="card list">${D.sales.length ? D.sales.map(x => `<div class="row" ${x.url ? `data-u="${esc(x.url)}"` : ""}>
     <div class="ic">${I.sparkle}</div><div class="rt"><b>${XP ? (x.ret ? t.ret : t.xr) : x.items.length ? esc(x.items[0].name) + (x.items.length > 1 ? ` +${x.items.length - 1}` : "") : (x.ret ? t.ret : "RADI jewelry")}</b>
      <div>${x.date} · ${x.time}${x.point ? " · " + esc(x.point) : ""}</div>${x.x && (x.x.xl || x.x.xe || (D.exch && (D.exch.by || {})[x.s])) ? exTag(t, x.x) : ""}</div>
     <div class="am ${x.ret ? "neg" : ""}">${m(x.sum)}${x.loyalty ? `<div>+${m(x.loyalty)}</div>` : ""}</div>${x.url ? '<span class="chev">›</span>' : ""}</div>`).join("") : `<div class="e" style="padding:30px 10px">${t.none}</div>`}</div>
`;
}
function bindMain(t) {
  if (document.getElementById("xup2")) document.getElementById("xup2").onclick = () => { haptic(); xtab = "tier"; render(); window.scrollTo(0, 0); };
  const A = document.getElementById("app");
  A.querySelectorAll("[data-u]").forEach(b => b.onclick = () => open(b.dataset.u));
  A.querySelectorAll("[data-v]").forEach(b => b.onclick = () => go(b.dataset.v));
  const inv = document.getElementById("xp-inv"); if (inv) inv.onclick = () => location.href = "/?inv=1" + location.hash;
  if (document.getElementById("mgr-w")) document.getElementById("mgr-w").onclick = () => open(D.manager.url);
  A.querySelectorAll("[data-l]").forEach(b => b.onclick = () => { if (b.dataset.l === lang) return; haptic(); lang = b.dataset.l; render(); post("/api/erptest/lang", {lang}); });
  if (document.getElementById("xp-ch")) document.getElementById("xp-ch").onclick = openChannel;
  if (document.getElementById("su")) document.getElementById("su").onclick = () => { haptic(); if (D.upgrade) open(D.upgrade); };
  if (document.getElementById("trk")) bindSlider();
  A.querySelectorAll("[data-xs]").forEach(b => b.onclick = e => { e.stopPropagation(); exClick(t, +b.dataset.xs, +b.dataset.xl); });
}
async function boot() {
  try {
    if (!XP && !tgInit()) { const v = await rdCloud(); if (v) rdTok.set(v); else return rdPhone(); }  // «👛 Hamyon» из меню, первый раз
    let r = await post("/api/erptest/me", {});
    if (!XP && r.status === 403 && tg && tg.initData && !rdForce && rdTok.get()) { rdForce = true; r = await post("/api/erptest/me", {}); }
    D = await r.json();
    if (!XP && (r.status === 403 || (r.ok && !D.linked))) { if (r.status === 403) rdTok.del(); return rdPhone(); }  // не привязан / вход устарел
    if (!r.ok && !(tg && tg.initData) && clTok()) { try { localStorage.removeItem("xp_cl"); } catch (e) {} location.replace("/"); return; }  // вход устарел — заново по номеру
    if (!r.ok) throw 0; }
  catch (e) { document.getElementById("app").innerHTML = `<div class="e">${XP ? `${L.uz.err}<br><br>${L.ru.err}` : "Internet yo'q. Qaytadan oching<br><br>Нет связи. Откройте ещё раз"}</div>`;
    if (document.getElementById("rh")) document.getElementById("rh").remove(); return; }
  if (document.getElementById("rh")) document.getElementById("rh").remove();
  loadMs = Math.round(performance.now() - t0); lang = D.lang in L ? D.lang : "uz"; document.documentElement.lang = lang; render();
}
boot();
</script></body></html>"""
