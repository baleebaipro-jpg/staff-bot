"""ERP: клиенты, долги и погашения, отчёты (как в BILLZ: Меню → Клиенты / Долги клиентов / Отчёт).

Видимость — как в транзакциях: владелец (и «Настройки ERP») видит всех; остальные — клиентов и долги своих продаж
(старший — ещё своей команды; кассир — ещё продаж, которые сам ввёл).
Долг — по продаже: сумма «В долг» (shop_sales.debt_amount) минус погашения (shop_debt_pays). Срок — shop_sales.debt_due.
"""
from datetime import datetime, timedelta

import json
import logging
import re

import config
import core
import shop

DEBT_DAYS = 30  # срок долга по умолчанию


def init() -> None:
    with core.db() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(shop_clients)")}
        for k, _t, _i in CF_KEYS:  # 4 поля клиента: город, тип магазина, чей клиент, тип оплаты
            if "cf_" + k not in cols:
                c.execute(f"ALTER TABLE shop_clients ADD COLUMN cf_{k} TEXT")
        c.execute("CREATE TABLE IF NOT EXISTS shop_debt_pays(id INTEGER PRIMARY KEY, sale_id INTEGER, client_id INTEGER, "
                  "amount REAL, pay_type_id INTEGER, by_uid INTEGER, note TEXT, created_at TEXT)")
        if "debt_due" not in {r[1] for r in c.execute("PRAGMA table_info(shop_sales)")}:
            c.execute("ALTER TABLE shop_sales ADD COLUMN debt_due TEXT")
        # заметки о клиенте — списком (как в BILLZ): каждая с датой и автором
        c.execute("CREATE TABLE IF NOT EXISTS shop_client_notes(id INTEGER PRIMARY KEY, client_id INTEGER, text TEXT, by_uid INTEGER, "
                  "by_name TEXT, src TEXT, created_at TEXT)")
        c.execute("CREATE INDEX IF NOT EXISTS shop_client_notes_c ON shop_client_notes(client_id)")
        if "erp_trial" not in {r[1] for r in c.execute("PRAGMA table_info(shop_clients)")}:  # XUPING Bonus «пробно из ERP»
            c.execute("ALTER TABLE shop_clients ADD COLUMN erp_trial INTEGER DEFAULT 0")
        if "silver_offer" not in {r[1] for r in c.execute("PRAGMA table_info(shop_clients)")}:  # XUPING: «🥈 Повышение до Silver»
            c.execute("ALTER TABLE shop_clients ADD COLUMN silver_offer INTEGER DEFAULT 0")
    if core.flag_once("client_notes_v1"):
        _migrate_notes()


_BX_NOTE = re.compile(r"^BILLZ (\d{4}-\d{2}-\d{2})?:\s*(.+)$")


def _migrate_notes() -> None:
    """Один раз: прежняя одна заметка клиента (и строки «BILLZ дата: текст» из переноса) → отдельные заметки."""
    with core.db() as c:
        for r in c.execute("SELECT id, note, created_at FROM shop_clients WHERE note IS NOT NULL AND note<>''").fetchall():
            own = []
            for line in r["note"].split("\n"):
                m = _BX_NOTE.match(line.strip())
                if m and c.execute("SELECT 1 FROM shop_client_notes WHERE client_id=? AND text=?", (r["id"], m[2].strip()[:1000])).fetchone():
                    continue
                if m:
                    c.execute("INSERT INTO shop_client_notes(client_id, text, by_name, src, created_at) VALUES(?, ?, 'BILLZ', 'billz', ?)",
                              (r["id"], m[2].strip()[:1000], (m[1] or "")[:10] + (" 00:00:00" if m[1] else "") or r["created_at"]))
                elif line.strip():
                    own.append(line)
            if own:
                c.execute("INSERT INTO shop_client_notes(client_id, text, by_name, src, created_at) VALUES(?, ?, '', 'old', ?)",
                          (r["id"], "\n".join(own).strip()[:1000], r["created_at"] or core.now().strftime(core.FMT)))


def notes(cid: int) -> list:
    with core.db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM shop_client_notes WHERE client_id=? AND COALESCE(company_id, 1)=? "
                                           "ORDER BY created_at DESC, id DESC", (int(cid), shop.company()))]  # у каждой компании свои заметки
    return [{"id": r["id"], "text": r["text"], "date": _dmy(r["created_at"]), "time": (r["created_at"] or "")[11:16],
             "by": core.name(r["by_uid"]) if r["by_uid"] else (r["by_name"] or ""), "by_uid": r["by_uid"], "billz": r["src"] == "billz"} for r in rows]


def card_extra(bot_id=None, phone: str = "") -> dict:
    """Карточка клиента в кабинете: заметки и покупки из RADI Kassa (найти по боту или по номеру)."""
    empty = {"rk_client": None, "rk_notes": [], "rk_sales": []}
    with core.db() as c:
        if not phone and bot_id:
            r = c.execute("SELECT phone FROM clients WHERE user_id=?", (int(bot_id),)).fetchone()
            phone = (r["phone"] if r else "") or ""
        sc = shop.by_phone(c, phone, "id, name") if shop._tail(phone) else None
        if not sc and bot_id:
            sc = c.execute("SELECT id, name FROM shop_clients WHERE bot_uid=?", (int(bot_id),)).fetchone()
        if not sc:
            return empty
        cid = sc["id"]
        sales = [dict(r) for r in c.execute(
            "SELECT id, created_at, amount, status, debt_amount FROM shop_sales WHERE client_id=? AND company_id=? "
            "ORDER BY id DESC LIMIT 200", (cid, shop.company()))]
    return {"rk_client": {"id": cid, "name": sc["name"] or "", "silver_offer": silver_offer(cid)}, "rk_notes": notes(cid),
            "rk_sales": [{"id": x["id"], "date": _dmy(x["created_at"]), "time": (x["created_at"] or "")[11:16],
                          "amount": round(x["amount"] or 0), "status": x["status"] or "ok",
                          "debt": round(x["debt_amount"] or 0)} for x in sales]}


def _merge_notes(nl: list, sale_notes: list) -> list:
    """Все заметки клиента: свои + из продаж, новые сверху."""
    key = lambda d, t: f"{d[6:10]}-{d[3:5]}-{d[0:2]} {t or ''}" if len(d or "") >= 10 else ""
    out = [dict(n, _t=key(n["date"], n["time"])) for n in nl] + sale_notes
    out.sort(key=lambda n: n["_t"], reverse=True)
    for n in out:
        n.pop("_t", None)
    return out


def last_note(cid: int) -> dict:
    n = notes(cid)
    return n[0] if n else None


def add_note(uid: int, cid: int, text: str):
    text = str(text or "").strip()[:1000]
    if not text:
        return False, "Напишите заметку."
    if not shop.has_access(uid):
        return False, "Нет доступа."
    with core.db() as c:
        if not c.execute("SELECT 1 FROM shop_clients WHERE id=?", (int(cid),)).fetchone():
            return False, "Клиент не найден."
        c.execute("INSERT INTO shop_client_notes(client_id, text, by_uid, src, created_at, company_id) VALUES(?, ?, ?, 'erp', ?, ?)",
                  (int(cid), text, uid, core.now().strftime(core.FMT), shop.company()))
    return True, "Заметка добавлена"


def delete_note(uid: int, nid: int):
    with core.db() as c:
        r = c.execute("SELECT * FROM shop_client_notes WHERE id=?", (int(nid),)).fetchone()
        if not r:
            return False, "Заметка не найдена."
        if r["by_uid"] != uid and shop.staff_row(uid).get("role") != "owner":
            return False, "Удалить может автор заметки или владелец."
        c.execute("DELETE FROM shop_client_notes WHERE id=?", (int(nid),))
    return True, "Заметка удалена"


REMIND_DAYS = (3, 1, 0, -5)  # напоминания клиенту: за 3 дня, за 1 день, в день срока и через 5 дней просрочки
REMIND_HOUR = 10  # в 10:00 по Ташкенту


def debt_reminders() -> None:
    """Раз в день (с 10:00): клиентам — напоминания о сроке долга; владельцу и продавцу — о просрочке (1-й и 5-й день)."""
    t = core.now()
    if t.hour < REMIND_HOUR or not core.flag_once(f"debt_remind:{t:%Y-%m-%d}"):
        return
    import erp_testbot
    today = t.date()
    with core.db() as c:
        sales = [dict(r) for r in c.execute("SELECT * FROM shop_sales WHERE status='ok' AND debt_amount>0 AND debt_due IS NOT NULL"
                                            + ("" if core.flag_json("billz_debt_remind") else " AND billz_order IS NULL"))]  # долги из BILLZ — без напоминаний, пока владелец не включит
        paid = _paid_map(c)
        cls = {r["id"]: dict(r) for r in c.execute("SELECT id, name, phone FROM shop_clients")}
    groups, xgroups, late = {}, {}, []
    for s in sales:
        d = _debt_row(s, paid, {})
        if d["state"] == "paid":
            continue
        try:
            days = (datetime.strptime(d["due_iso"][:10], "%Y-%m-%d").date() - today).days
        except (ValueError, AttributeError):
            continue
        if days in REMIND_DAYS and s.get("company_id") == erp_testbot.radi_co():  # тестовый бот — только долги RADI
            groups.setdefault((s["client_id"], days), []).append(d)
        elif days in REMIND_DAYS and s.get("company_id") == erp_testbot.XUPING_CO:  # долги XUPING — в XUPING Bonus
            xgroups.setdefault((s["client_id"], days), []).append(d)
        if days in (-1, -5):
            late.append((s, d, -days))
    msgs = []
    for (cid, days), rows in groups.items():
        msgs += erp_testbot.debt_remind_texts(cid, rows, days)
    if msgs:
        erp_testbot._send_bg(msgs)
    T = erp_testbot.T
    for (cid, days), rows in xgroups.items():
        try:
            erp_testbot.xp_send(cid, lambda lang, rows=rows, days=days: T[lang]["rem"][days] + "\n\n" + "\n".join(
                T[lang]["rem_row"].format(id=r["sale_id"], date=r["date"], left=erp_testbot._money(r["left"], lang), due=r["due"]) for r in rows))
        except Exception:  # noqa: BLE001
            logging.exception("XUPING Bonus: напоминание о долге")
    if late:
        lines = []
        with core.db() as c:
            for s, d, n in late:
                cl = cls.get(s["client_id"]) or {}
                left = f"{d['left']:,.0f}".replace(",", " ")
                line = (f"⚠️ Просрочен долг ({n} дн.): {cl.get('name') or cl.get('phone') or '—'} {cl.get('phone') or ''} — "
                        f"{left} по продаже №{s['id']} от {d['date']}, срок был {d['due']}")
                lines.append(line)
                if s["seller_id"] and s["seller_id"] not in config.ADMINS:
                    core.notify(c, s["seller_id"], line)
            core.notify_admins(c, "\n".join(lines[:40]))


def default_due() -> str:
    return (core.now() + timedelta(days=DEBT_DAYS)).strftime("%Y-%m-%d")


def _frozen_list(fb) -> list:
    with core.db() as c:
        ct = {r["id"]: r["contract"] for r in c.execute("SELECT id, contract FROM shop_sales WHERE id IN (%s)"
                                                         % ",".join(str(int(b["sale_id"] or 0)) for b in fb))} if fb else {}
    return [{"id": b["id"], "amount": b["amount"], "sale_id": b["sale_id"], "until": _dmy(b["unfreeze_at"]),
             "due": b["unfreeze_at"][:10] <= core.now().strftime("%Y-%m-%d"),
             "contract": (b.get("contract") if "contract" in b else "") or ct.get(b["sale_id"]) or ""} for b in fb]


def _owner_view(uid) -> bool:
    me = shop.staff_row(uid)
    return me.get("role") == "owner" or "settings" in me.get("perms", [])


def _sale_ok(uid, who, s) -> bool:
    return who is None or s["seller_id"] in who or s["cashier_id"] == uid


def _visible_sales(c, uid, where="1", args=()):
    who = None if _owner_view(uid) else shop.visible_sellers(uid)
    rows = c.execute(f"SELECT * FROM shop_sales WHERE company_id=? AND {where}", (shop.company(), *args)).fetchall()
    return [dict(r) for r in rows if _sale_ok(uid, who, r)]


def _paid_map(c) -> dict:
    return {r[0]: r[1] for r in c.execute("SELECT sale_id, SUM(amount) FROM shop_debt_pays GROUP BY sale_id")}


def _dmy(s) -> str:
    s = str(s or "")
    return f"{s[8:10]}.{s[5:7]}.{s[:4]}" if len(s) >= 10 else ""


# ---------- клиенты ----------

def _managed(c, uid) -> set:
    """Клиенты, за которыми закреплён менеджер uid (их он видит полностью, даже если продавал не он)."""
    return {r[0] for r in c.execute("SELECT id FROM shop_clients WHERE manager_id=?", (uid,))}


def manager_name(mid) -> str:
    return core.name(mid) if mid and (core.employee(mid) or core.is_admin(mid)) else ""


# ---------- статус клиента (Bronza / Silver / Gold) — один на всё: ERP, бот XUPING Bonus, кабинет → Клиенты ----------
# Связь по номеру телефона. Порядок: клиент бота (clients.tier) → клиент магазина BILLZ (store_tiers) → своё поле ERP.
# Меняет только владелец; в боте — через core.set_client_tier (клиенту приходит обычное «статус изменён»).
# Клиента ещё нет в боте — статус хранится в ERP (и в store_tiers, если он есть в BILLZ) и применится, когда он зарегистрируется.

def _tier_maps(c):
    bot = {}
    for r in c.execute("SELECT user_id, phone, tier FROM clients WHERE phone IS NOT NULL AND phone<>''"):
        t = shop._tail(r["phone"])
        if t:
            bot[t] = (r["user_id"], r["tier"] or "bronza")
    store = {}
    try:
        for r in c.execute("SELECT b.phone_tail, s.tier, s.set_at FROM store_tiers s JOIN billz_clients b ON b.id=s.billz_id"):
            t = shop._tail(r["phone_tail"])
            if t:
                store[t] = (r["tier"], r["set_at"] or "")
    except Exception:  # noqa: BLE001 — нет таблицы billz_clients (тест)
        pass
    return bot, store


_BOT_REAL = "NOT (COALESCE(source,'')='import' AND lang IS NULL)"  # импорт из файла без входа в бот — не считается


def _radi_bot(c) -> tuple:
    """Клиенты в боте RADI (Hamyon, erp_test_users): (id клиентов, хвосты номеров)."""
    ids, tails = set(), set()
    for cid_, ph in c.execute("SELECT client_id, phone FROM erp_test_users"):
        if cid_:
            ids.add(cid_)
        t = shop._tail(ph or "")
        if t:
            tails.add(t)
    return ids, tails


def bot_check(c, co: int = None):
    """Функция r -> «в боте своей компании»: XUPING (1) — XUPING Bonus, другие (RADI) — бот RADI."""
    co = shop.company() if co is None else co
    if co == 1:
        xt = _bot_tails(c)
        return lambda r: shop._tail(r["phone"] or "") in xt or shop._tail((r["phone2"] if "phone2" in r.keys() else "") or "") in xt
    try:
        ids, rt = _radi_bot(c)
    except Exception:  # noqa: BLE001 — таблицы бота RADI ещё нет
        ids, rt = set(), set()
    return lambda r: r["id"] in ids or shop._tail(r["phone"] or "") in rt or shop._tail((r["phone2"] if "phone2" in r.keys() else "") or "") in rt


def _bot_tails(c) -> set:
    """Номера (хвосты) клиентов, которые сами зарегистрировались в боте XUPING Bonus."""
    out = set()
    for (ph,) in c.execute(f"SELECT phone FROM clients WHERE phone IS NOT NULL AND phone<>'' AND {_BOT_REAL}"):
        t = shop._tail(ph)
        if t:
            out.add(t)
    return out


def plus_keys() -> tuple:
    """Статус Plus — только "plus". Gold — отдельный будущий статус выше Silver (не Plus).
    Переходное: пока в config.CLIENT_TIERS нет "plus" (сессия XUPING Bonus ещё не перевела gold → plus) — Plus = "gold"."""
    return ("plus",) if "plus" in config.CLIENT_TIERS else ("gold",)


def tier_one(c, r) -> str:
    """Статус одного клиента (строка shop_clients) — как _tier_of, без загрузки всех клиентов."""
    t = shop._tail(r["phone"] or "")
    bot, store = {}, {}
    if t:
        bs = [x for x in c.execute("SELECT user_id, phone, tier FROM clients WHERE phone LIKE ?", ("%" + t,)) if shop._tail(x["phone"]) == t]
        b = bs[-1] if bs else None  # как в _tier_maps: последняя запись с этим номером
        if b:
            bot[t] = (b["user_id"], b["tier"] or "bronza")
        try:
            s = c.execute("SELECT s.tier, s.set_at FROM store_tiers s JOIN billz_clients b ON b.id=s.billz_id WHERE b.phone_tail=?",
                          (t,)).fetchone()
            if s:
                store[t] = (s["tier"], s["set_at"] or "")
        except Exception:  # noqa: BLE001 — нет таблиц (тест)
            pass
    return _tier_of(r, bot, store)


def is_plus(c, cid, co=None) -> bool:
    """Клиент XUPING со статусом Plus (бывший Gold): кэшбэк Plus и обмен на каждую покупку. Только компания XUPING."""
    if (shop.company() if co is None else co) != 1 or not cid:
        return False
    r = c.execute("SELECT * FROM shop_clients WHERE id=?", (int(cid),)).fetchone()
    return bool(r) and tier_one(c, r) in plus_keys()


def _tier_of(r, bot, store) -> str:
    """Текущий статус клиента ERP (строка shop_clients)."""
    t = shop._tail(r["phone"])
    own = r["tier"] if "tier" in r.keys() else None
    if own and not (r["tier_sync"] if "tier_sync" in r.keys() else 1):
        return own  # выставлен в ERP, клиент ещё не в боте — ждёт регистрации
    if t in bot:
        return core.tier_of({"tier": bot[t][1]})
    if t in store and (not own or (store[t][1] or "") >= (r["tier_at"] or "")):
        return core.tier_of({"tier": store[t][0]})
    return core.tier_of({"tier": own})


def tier_info(key: str) -> dict:
    t = config.CLIENT_TIERS.get(key, {})
    return {"key": key, "title": t.get("title", key), "emoji": t.get("emoji", "")}


def set_trial(uid: int, cid: int, on: bool):
    """XUPING Bonus «пробно из ERP» для этого клиента (только владелец): в боте он видит кабинет с данными RADI ERP."""
    if shop.staff_row(uid).get("role") != "owner":
        return False, "Только владелец."
    import erp_testbot
    erp_testbot.init()
    with core.db() as c:
        if not c.execute("UPDATE shop_clients SET erp_trial=? WHERE id=?", (1 if on else 0, int(cid))).rowcount:
            return False, "Клиент не найден."
    return True, ("Пробно включено: в XUPING Bonus клиент видит данные из RADI ERP" if on else "Пробно выключено: снова данные BILLZ")


def silver_offer(cid) -> bool:
    """XUPING: клиенту открыт переход на Silver (выключатель в карточке R-Kassa и в кабинете → Клиенты)."""
    if not cid:
        return False
    with core.db() as c:
        r = c.execute("SELECT silver_offer FROM shop_clients WHERE id=?", (int(cid),)).fetchone()
    return bool(r and r["silver_offer"])


def silver_total(c, cid: int) -> float:
    """Покупки клиента в XUPING за всё время (продажи − возвраты, со скидкой; перенесённые из BILLZ — тоже)."""
    r = c.execute("SELECT COALESCE(SUM(CASE WHEN status='ok' THEN amount - COALESCE(discount, 0) "
                  "WHEN status='return' THEN -(amount - COALESCE(discount, 0)) ELSE 0 END), 0) "
                  "FROM shop_sales WHERE client_id=? AND COALESCE(company_id, 1)=1", (int(cid),)).fetchone()
    return float(r[0] or 0)


def silver_auto(cid: int = None) -> int:
    """«🥈 Повышение до Silver» само: покупки в XUPING за всё время ≥ «Минимум покупок для Silver» (R-Kassa → Настройки →
    Баллы) — у клиента Bronza включается выключатель (и сообщение в XUPING Hamyon, как при ручном включении). Только
    включает; выключает человек. cid — один клиент (после продажи), None — все. Возвращает, скольким включено."""
    need = float(shop.settings().get("silver_min") or 0)
    if need <= 0:
        return 0
    with core.db() as c:
        q = ("SELECT sc.* FROM shop_clients sc JOIN shop_client_co m ON m.client_id=sc.id AND m.company_id=1 "
             "WHERE COALESCE(sc.silver_offer, 0)=0" + (" AND sc.id=?" if cid else ""))
        rows = c.execute(q, (int(cid),) if cid else ()).fetchall()
        if not rows:
            return 0
        tbot, tstore = _tier_maps(c)
        hit = [r["id"] for r in rows if _tier_of(r, tbot, tstore) == "bronza" and silver_total(c, r["id"]) >= need - 0.5]
    for i in hit:
        try:
            set_silver(None, i, True, auto=f"(сам: покупки от {need:,.0f})".replace(",", " "))
        except Exception:  # noqa: BLE001
            logging.exception("XUPING: авто «Повышение до Silver» %s", i)
    if hit:
        logging.info("XUPING: «Повышение до Silver» само — %s клиентов (покупки от %s)", len(hit), need)
    return len(hit)


def set_silver(uid: int, cid: int, on: bool, auto: str = ""):
    """«🥈 Повышение до Silver» вкл / выкл (владелец или руководитель). Включили — в кабинете клиента вместо «Tez orada ⏳»
    кнопка в бот подписки и сообщение в XUPING Hamyon (один раз на включение); выключили — тихо снова «Tez orada»."""
    if not auto and shop.staff_row(uid).get("role") != "owner" and not core.is_admin(uid):
        return False, "Только владелец."
    with core.db() as c:
        r = c.execute("SELECT silver_offer FROM shop_clients WHERE id=?", (int(cid),)).fetchone()
        if not r:
            return False, "Клиент не найден."
        c.execute("UPDATE shop_clients SET silver_offer=? WHERE id=?", (1 if on else 0, int(cid)))
        _blog(c, int(cid), "silver", "🥈 Повышение до Silver: " + ("включено" if on else "выключено") + (" " + auto if auto else ""), None, uid)
    if not on:
        return True, "🥈 Повышение до Silver выключено — у клиента снова «Tez orada ⏳»"
    if r["silver_offer"]:
        return True, "🥈 Повышение до Silver уже включено"
    sent = False
    try:
        import erp_testbot
        import i18n
        import json
        buid = erp_testbot.xp_bot_uid(int(cid))
        url = getattr(config, "SILVER_UPGRADE_URL", "") or ""
        cl = core.get_client(buid) if buid else None
        if cl and cl.get("step") == "done" and url:  # только зарегистрированным в XUPING Hamyon
            lang = cl.get("lang")
            with core.db() as c:
                c.execute("INSERT INTO outbox(chat_id, text, markup, via) VALUES(?, ?, ?, 'client')",
                          (buid, i18n.t(lang, "silver_open"), json.dumps([[[i18n.t(lang, "silver_open_btn"), "url:" + url]]])))
            sent = True
    except Exception:  # noqa: BLE001 — выключатель уже сохранён
        logging.exception("XUPING: сообщение «Повышение до Silver»")
    return True, "🥈 Повышение до Silver включено" + (" — клиенту отправлено сообщение" if sent else " (клиента нет в боте — увидит в кабинете)")


def set_tier(uid: int, cid: int, tier: str):
    """Владелец меняет статус в ERP → тот же статус в боте XUPING Bonus и в кабинете (Клиенты)."""
    if shop.staff_row(uid).get("role") != "owner":
        return False, "Статус клиента меняет только владелец."
    if tier not in config.CLIENT_TIERS:
        return False, "Такого статуса нет."
    with core.db() as c:
        r = c.execute("SELECT * FROM shop_clients WHERE id=?", (int(cid),)).fetchone()
        if not r:
            return False, "Клиент не найден."
        t = shop._tail(r["phone"])
        bs = [x for x in c.execute("SELECT user_id, phone FROM clients WHERE phone LIKE ?", ("%" + t,)) if shop._tail(x["phone"]) == t] if t else []
        bot = bs[-1] if bs else None  # как в tier_one: последняя запись с этим номером
        bz = None
        try:
            bz = c.execute("SELECT id FROM billz_clients WHERE phone_tail=? LIMIT 1", (t,)).fetchone() if t else None
        except Exception:  # noqa: BLE001
            pass
        c.execute("UPDATE shop_clients SET tier=?, tier_at=?, tier_sync=? WHERE id=?",
                  (tier, core.now().strftime(core.FMT), 1 if bot else 0, int(cid)))
    if bz:
        core.set_store_tier(bz["id"], tier)  # сам найдёт клиента бота и сообщит ему
    if bot:
        core.set_client_tier(bot["user_id"], tier)  # в боте + сообщение клиенту (если статус изменился)
    return True, f"Статус: {core.tier_title(tier)}" + ("" if bot else " — клиента пока нет в боте, применится при регистрации")


def apply_pending_tiers() -> None:
    """Статус, выставленный в ERP до регистрации, — применить в боте, когда клиент там появился (вызывается из shop.daily)."""
    with core.db() as c:
        rows = [dict(r) for r in c.execute("SELECT id, phone, tier FROM shop_clients WHERE tier IS NOT NULL AND tier_sync=0")]
        todo = []
        for r in rows:
            t = shop._tail(r["phone"])
            b = c.execute("SELECT user_id FROM clients WHERE phone LIKE ?", ("%" + t,)).fetchone() if t else None
            if b:
                todo.append((b["user_id"], r["tier"]))
                c.execute("UPDATE shop_clients SET tier_sync=1 WHERE id=?", (r["id"],))
    for u, tier in todo:
        try:
            core.set_client_tier(u, tier)
        except Exception:  # noqa: BLE001
            logging.exception("erp tier apply")


_SRCH_JUNK = re.compile(r"[\s'`ʻʼ‘’\-+().,/№#]+")


def _norm(t: str) -> str:
    return _SRCH_JUNK.sub(" ", str(t or "").lower()).strip()


def _hit(q: str, r: dict, extra: str, tbot, tstore) -> bool:
    """Поиск клиента по всему: имя (и цифры в нём), оба телефона (любая часть), заметки, № чека / договора,
    статус, менеджер. Регистр, пробелы и знаки не важны; слова можно смешивать: «iqboloy 4358»."""
    try:
        k = _tier_of(r, tbot, tstore) or ""
        tier = f"{k} {tier_info(k)['title']}" if k else ""
    except Exception:  # noqa: BLE001
        tier = ""
    phones = " ".join("".join(ch for ch in str(r.get(k) or "") if ch.isdigit()) for k in ("phone", "phone2"))
    hay = _norm(" ".join([r.get("name") or "", phones, r.get("note") or "", r.get("billz_id") or "", r.get("birth") or "",
                          tier, manager_name(r.get("manager_id")) or "", extra]))
    qn = _norm(q)
    if not qn:
        return True
    if all(w in hay for w in qn.split()):
        return True
    flat, qf = hay.replace(" ", ""), qn.replace(" ", "")
    if len(qf) >= 3 and qf in flat:  # «iqboloy soliyeva» = «iqboloysoliyeva», «90 123 45 67» = «901234567»
        return True
    digits = "".join(ch for ch in qn if ch.isdigit())
    words = [w for w in qn.split() if not w.isdigit()]
    return len(digits) >= 3 and digits in phones and all(w in hay for w in words)


def _contract_eq(q: str, ct: str) -> bool:
    """Поиск = номер договора рассрочки: «1169» = «№ 1169» = «UN-1169»; знаки, пробелы и регистр не важны."""
    qf, cf = _norm(q).replace(" ", ""), _norm(ct).replace(" ", "")
    if not qf or not cf:
        return False
    if qf == cf:
        return True
    qd, cd = "".join(ch for ch in qf if ch.isdigit()), "".join(ch for ch in cf if ch.isdigit())
    return qd == qf and len(qd) >= 2 and qd.lstrip("0") == cd.lstrip("0") and qd.lstrip("0") != ""


_BX_INFO = {"key": None, "map": {}}

# ---------- 4 поля клиента (раньше — «Группы» в BILLZ): город, тип магазина, чей клиент, тип оплаты ----------
CF_KEYS = [("city", "Город", "🏙"), ("shop", "Тип магазина", "🏪"), ("owner", "Чей клиент", "👤"), ("pay", "Тип оплаты", "💳")]
CF_DEFAULT = {"city": [], "shop": [], "owner": ["33-70", "43-00", "71-18", "71-13"], "pay": ["NASIYA"]}
_CF_APPLIED = {"key": None}


def cf_opts() -> dict:
    """Списки значений для выбора (Настройки → «Поля клиента»)."""
    v = core.flag_json("client_cf_opts")
    v = v if isinstance(v, dict) else {}
    return {k: [str(x) for x in (v.get(k) if isinstance(v.get(k), list) else CF_DEFAULT[k])] for k, _t, _i in CF_KEYS}


def cf_map() -> dict:
    """Группа BILLZ → поле (city / shop / owner / pay) или skip (удалить)."""
    v = core.flag_json("client_cf_map")
    return v if isinstance(v, dict) else {}


def cf_classify(g: str, m: dict = None):
    g = str(g or "").strip()
    m = cf_map() if m is None else m
    if g in m:
        return m[g]
    if re.fullmatch(r"\d{2}\s*-\s*\d{2}", g):
        return "owner"
    if "nasiya" in g.lower():
        return "pay"
    if re.match(r"(level|levek|левел)\b", g.lower()):
        return "skip"
    return None


def _bx_groups_all(c) -> dict:
    """billz_id → все группы клиента из копии BILLZ."""
    out = {}
    try:
        for bid, data in c.execute("SELECT id, data FROM bx_cards"):
            try:
                x = json.loads(data or "{}")
            except ValueError:
                continue
            gn = x.get("group_names") or [g.get("name") for g in (x.get("groups") or []) if isinstance(g, dict) and g.get("name")]
            out[bid] = [str(g).strip() for g in (gn or []) if g and str(g).strip()]
    except Exception:  # noqa: BLE001 — переноса из BILLZ не было
        return {}
    return out


def cf_apply(force: bool = False) -> int:
    """Группы BILLZ → в пустые поля клиента (что уже выбрано — не трогаем). Новые значения — в списки выбора."""
    with core.db() as c:
        try:
            key = (c.execute("SELECT COUNT(*), MAX(at) FROM bx_cards").fetchone()[:], json.dumps(cf_map(), sort_keys=True))
        except Exception:  # noqa: BLE001
            return 0
        if not force and _CF_APPLIED["key"] == key:
            return 0
        groups, m, opts, n = _bx_groups_all(c), cf_map(), cf_opts(), 0
        add = {k: [] for k, _t, _i in CF_KEYS}
        for r in c.execute("SELECT id, billz_id, cf_city, cf_shop, cf_owner, cf_pay FROM shop_clients WHERE billz_id IS NOT NULL AND billz_id<>''").fetchall():
            upd = {}
            for g in groups.get(r["billz_id"]) or []:
                k = cf_classify(g, m)
                if k in add and not r["cf_" + k] and k not in upd:
                    upd[k] = g
                    if g not in opts[k] and g not in add[k]:
                        add[k].append(g)
            if upd:
                c.execute("UPDATE shop_clients SET " + ", ".join(f"cf_{k}=?" for k in upd) + " WHERE id=?", (*upd.values(), r["id"]))
                n += 1
    if any(add.values()):
        core.flag_json("client_cf_opts", {k: opts[k] + add[k] for k in opts})
    _CF_APPLIED["key"] = key
    return n


def cf_unsorted() -> list:
    """Группы BILLZ, которые программа сама не разложила (город или тип магазина — решает владелец): [(группа, клиентов)]."""
    with core.db() as c:
        groups, m = _bx_groups_all(c), cf_map()
        ids = {r[0] for r in c.execute("SELECT billz_id FROM shop_clients WHERE billz_id IS NOT NULL")}
    cnt = {}
    for bid, gl in groups.items():
        if bid in ids:
            for g in gl:
                if cf_classify(g, m) is None:
                    cnt[g] = cnt.get(g, 0) + 1
    return sorted(cnt.items(), key=lambda x: -x[1])


def cf_settings(uid: int, d: dict):
    """Настройки → «Поля клиента» (только владелец): списки значений и куда отнести группы BILLZ."""
    if shop.staff_row(uid).get("role") != "owner":
        return False, "Только владелец."
    keys = [k for k, _t, _i in CF_KEYS]
    if d.get("group") is not None:
        g, k = str(d.get("group") or "").strip(), d.get("to")
        if not g or k not in keys + ["skip"]:
            return False, "Проверьте данные."
        m = cf_map()
        m[g] = k
        core.flag_json("client_cf_map", m)
        n = cf_apply(force=True)
        return True, f"✅ «{g}» → {dict((a, b) for a, b, _ in CF_KEYS).get(k, 'удалено')}" + (f" · клиентов: {n}" if n else "")
    if d.get("key") in keys:
        vals = []
        for v in d.get("values") or []:
            v = re.sub(r"\s+", " ", str(v or "")).strip()[:40]
            if v and v not in vals:
                vals.append(v)
        o = cf_opts()
        o[d["key"]] = vals[:100]
        core.flag_json("client_cf_opts", o)
        return True, "✅ Сохранено"
    return False, "Проверьте данные."


def _bx_info(c) -> dict:
    """Из скачанной копии BILLZ: дата регистрации, группа (level 1…), теги, магазин — по billz_id. Кэш, пока копия та же."""
    try:
        key = (c.execute("SELECT COUNT(*) FROM bx_clients").fetchone()[0],
               c.execute("SELECT COUNT(*), MAX(at) FROM bx_cards").fetchone()[:])
    except Exception:  # noqa: BLE001 — переноса из BILLZ ещё не было
        return {}
    if _BX_INFO["key"] == key:
        return _BX_INFO["map"]
    m = {}
    for bid, data in c.execute("SELECT id, data FROM bx_clients"):
        try:
            x = json.loads(data or "{}")
        except ValueError:
            continue
        m[bid] = {"reg": str(x.get("created_at") or "")[:19].replace("T", " ")}
    for bid, data in c.execute("SELECT id, data FROM bx_cards"):
        try:
            x = json.loads(data or "{}")
        except ValueError:
            continue
        d = m.setdefault(bid, {"reg": ""})
        gn = x.get("group_names") or [g.get("name") for g in (x.get("groups") or []) if isinstance(g, dict) and g.get("name")]
        d["groups"] = [str(g) for g in (gn or []) if g][:4]
        d["tags"] = [str(t) for t in (x.get("tag_names") or []) if t][:6]
        rs = x.get("registered_shop") if isinstance(x.get("registered_shop"), dict) else {}
        d["shop"] = x.get("registered_shop_name") or rs.get("name") or ""
    _BX_INFO.update(key=key, map=m)
    return m


def _num(v):
    try:
        return float(str(v).replace(" ", "").replace(",", ".")) if str(v or "").strip() != "" else None
    except ValueError:
        return None


def _flt_ok(f: dict, x: dict, a: dict, r: dict, cos: set) -> bool:
    """Фильтр «Все клиенты»: статус, компания, менеджер, покупки (кол-во / сумма), долг, последняя покупка, день рождения."""
    tiers = f.get("tier") or []
    if isinstance(tiers, str):
        tiers = [tiers]
    if tiers and x["tier"] not in tiers:
        return False
    co = f.get("co")
    if co and int(co) not in cos:
        return False
    m = f.get("manager")
    if m == "none" and r.get("manager_id"):
        return False
    if m and m != "none" and str(r.get("manager_id") or "") != str(m):
        return False
    for key, val in (("n", a["n"]), ("sum", a["sum"])):
        lo, hi = _num(f.get(key + "_min")), _num(f.get(key + "_max"))
        if (lo is not None and val < lo) or (hi is not None and val > hi):
            return False
    if f.get("debt") == "yes" and not a["debt"] > 0:
        return False
    if f.get("debt") == "no" and a["debt"] > 0:
        return False
    last = str(f.get("last") or "")
    if last == "never" and a["n"]:
        return False
    if last.isdigit():  # не покупали больше N дней (с покупками)
        cut = (core.now() - timedelta(days=int(last))).strftime(core.FMT)
        if not a["n"] or a["last"] >= cut:
            return False
    if last.startswith("in"):  # покупали за последние N дней
        cut = (core.now() - timedelta(days=int(last[2:] or 30))).strftime(core.FMT)
        if not a["n"] or a["last"] < cut:
            return False
    if f.get("bot") == "yes" and not x.get("in_bot"):
        return False
    if f.get("bot") == "no" and x.get("in_bot"):
        return False
    if f.get("bday"):
        b = str(r.get("birth") or "")
        if len(b) < 10 or b[5:7] != core.now().strftime("%m"):
            return False
    if f.get("shop") and (x.get("shop") or "") != f["shop"]:
        return False
    for k, _t, _i in CF_KEYS:  # 4 поля клиента; «-» — не заполнено
        v = f.get("cf_" + k)
        if v and ((r.get("cf_" + k) or "") != v if v != "-" else r.get("cf_" + k)):
            return False
    for key, val in (("reg", (x.get("reg") or "")[:10]), ("last", (a["last"] or "")[:10])):  # периоды «с … по …» (ГГГГ-ММ-ДД)
        lo, hi = str(f.get(key + "_from") or ""), str(f.get(key + "_to") or "")
        if (lo or hi) and not val:
            return False
        if (lo and val < lo) or (hi and val > hi):
            return False
    lo, hi = str(f.get("bd_from") or ""), str(f.get("bd_to") or "")  # день рождения: «ММ-ДД» … «ММ-ДД», через Новый год тоже
    if lo or hi:
        b = str(r.get("birth") or "")
        if len(b) < 10:
            return False
        md, lo, hi = b[5:10], lo or "01-01", hi or "12-31"
        if not ((lo <= md <= hi) if lo <= hi else (md >= lo or md <= hi)):
            return False
    return True


WEEK_DAYS, LOST_DAYS, BDAY_DAYS = 7, 90, 7  # плитки «Все клиенты»: новые за неделю, не возвращаются (1 покупка, 90+ дней), ДР


def clients(uid: int, q: str = "", offset: int = 0, limit: int = 50, mine: bool = False, flt: dict = None) -> dict:
    q = str(q or "").strip().lower()
    flt = flt if isinstance(flt, dict) else {}
    digits = "".join(ch for ch in q if ch.isdigit())
    with core.db() as c:
        sales = _visible_sales(c, uid, "status='ok'")
        my = _managed(c, uid)
        if my:  # продажи своих клиентов — все, даже чужие
            seen = {s["id"] for s in sales}
            sales += [dict(r) for r in c.execute("SELECT * FROM shop_sales WHERE company_id=? AND status='ok' AND client_id IN (%s)"
                                                 % ",".join(map(str, my)), (shop.company(),)) if r["id"] not in seen]
        paid = _paid_map(c)
        agg = {}
        for s in sales:
            a = agg.setdefault(s["client_id"], {"n": 0, "sum": 0, "last": "", "debt": 0})
            a["n"] += 1
            a["sum"] += s["amount"] - (s["discount"] or 0)
            a["last"] = max(a["last"], s["created_at"])
            a["debt"] += max(0, (s["debt_amount"] or 0) - (paid.get(s["id"]) or 0))
        rows = None
    try:
        cf_apply()
    except Exception:  # noqa: BLE001
        logging.exception("ERP: поля клиента из групп BILLZ")
    with core.db() as c:
        mem = {r[0]: r[1] for r in c.execute("SELECT client_id, hidden FROM shop_client_co WHERE company_id=?", (shop.company(),))}
        rows = [dict(r, hidden=mem[r["id"]]) for r in c.execute("SELECT * FROM shop_clients ORDER BY id DESC") if r["id"] in mem]
        bal = shop.balances(c)
        tbot, tstore = _tier_maps(c)
        bx = _bx_info(c)
        pt_title = {r_[0]: r_[1] for r_ in c.execute("SELECT id, title FROM shop_points")}
        first_pt = {}  # магазин первой покупки — «магазин регистрации» у клиентов, созданных в ERP
        for cid_, pid_ in c.execute("SELECT client_id, point_id FROM shop_sales WHERE status='ok' ORDER BY created_at DESC, id DESC"):
            first_pt[cid_] = pid_
        cos_of = {}  # в каких компаниях клиент покупал — только эта (у каждой компании свои клиенты)
        for cid_, co_ in c.execute("SELECT DISTINCT client_id, company_id FROM shop_sales WHERE status='ok' AND company_id=?", (shop.company(),)):
            cos_of.setdefault(cid_, set()).add(co_ or 1)
        co_title = {r_[0]: r_[1] for r_ in c.execute("SELECT id, title FROM shop_companies")}
        in_bot = bot_check(c)  # «В боте» — бот своей компании (XUPING Bonus / бот RADI)
        hay_extra, con_hit = {}, {}
        if q:  # заметки и номера чеков / договоров — тоже ищутся
            for n in c.execute("SELECT client_id, text FROM shop_client_notes WHERE COALESCE(company_id, 1)=?", (shop.company(),)):
                hay_extra[n[0]] = hay_extra.get(n[0], "") + " " + (n[1] or "")
            for s in sales:
                hay_extra[s["client_id"]] = (hay_extra.get(s["client_id"], "") + f" #{s['id']} {s['id']} "
                                             f"{s.get('contract') or ''} {s.get('note') or ''}")
            # номера договоров рассрочки (продажи + замороженные бонусы) — точное совпадение ставится первым
            cons = [(s["client_id"], s.get("contract")) for s in sales]
            sids_ = {s["id"] for s in sales}
            cons += [(b[0], b[1]) for b in c.execute("SELECT client_id, contract, sale_id FROM shop_bonus WHERE COALESCE(contract, '')<>''")
                     if not b[2] or b[2] in sids_]
            for cid_, ct_ in cons:
                if ct_ and _contract_eq(q, ct_):
                    con_hit.setdefault(cid_, [])
                    if str(ct_).strip() not in con_hit[cid_]:
                        con_hit[cid_].append(str(ct_).strip())
                    hay_extra[cid_] = hay_extra.get(cid_, "") + " " + str(ct_)
    owner = _owner_view(uid)
    out, mgr_ids, shops = [], set(), set()
    # плитки над списком (как в BILLZ): всего · новые за 7 дней · не возвращаются · дни рождения в ближайшие 7 дней
    today = core.now().date()
    week_cut = (today - timedelta(days=WEEK_DAYS)).strftime("%Y-%m-%d")
    lost_cut = (core.now() - timedelta(days=LOST_DAYS)).strftime(core.FMT)
    bdays = {(today + timedelta(days=i)).strftime("%m-%d"): i for i in range(BDAY_DAYS + 1)}  # «ММ-ДД» → через сколько дней
    stats = {"total": 0, "week": 0, "lost": 0, "bday": 0}
    quick = str(flt.get("quick") or "")
    for r in rows:
        a = agg.get(r["id"])
        if mine and r["id"] not in my:
            continue
        if r.get("hidden"):  # «удалён» владельцем (есть продажи — только скрыт)
            continue
        if not owner and not a and r["id"] not in my:
            continue
        if r.get("manager_id"):
            mgr_ids.add(r["manager_id"])
        a = a or {"n": 0, "sum": 0, "last": "", "debt": 0}
        b = bx.get(r.get("billz_id") or "") or {}
        reg = b.get("reg") or r["created_at"] or ""  # дата регистрации — как в BILLZ (у перенесённых — из BILLZ)
        qk = {"week": reg[:10] >= week_cut, "lost": a["n"] == 1 and a["last"] < lost_cut,
              "bday": len(str(r.get("birth") or "")) >= 10 and str(r["birth"])[5:10] in bdays}
        stats["total"] += 1
        for k_, v_ in qk.items():
            stats[k_] += 1 if v_ else 0
        if quick in qk and not qk[quick]:
            continue
        if q and not _hit(q, r, hay_extra.get(r["id"], ""), tbot, tstore):
            continue
        tier = _tier_of(r, tbot, tstore)
        cos = cos_of.get(r["id"]) or set()
        shop_n = b.get("shop") or pt_title.get(first_pt.get(r["id"])) or ""
        if shop_n:
            shops.add(shop_n)
        ib = in_bot(r)
        if flt and not _flt_ok(flt, {"tier": tier, "in_bot": ib, "shop": shop_n, "reg": reg}, a, r, cos):
            continue
        out.append({"id": r["id"], "name": r["name"] or "", "phone": r["phone"] or "", "count": a["n"], "total": round(a["sum"], 2),
                    "manager": manager_name(r.get("manager_id")), "tier": tier, "in_bot": ib, "erp_trial": bool(r.get("erp_trial")),
                    "cos": [co_title.get(k, "") for k in sorted(cos) if co_title.get(k)],
                    "last": _dmy(a["last"]), "debt": round(a["debt"], 2), "points": round(bal.get(r["id"]) or 0, 2),
                    "gender": {"f": "Женский", "m": "Мужской"}.get(r.get("gender") or "", ""), "birth": _dmy(r.get("birth") or ""),
                    "reg": _dmy(reg), "groups": b.get("groups") or [], "tags": b.get("tags") or [], "shop": shop_n,
                    "cf": {k: r.get("cf_" + k) or "" for k, _t, _i in CF_KEYS}, "contracts": con_hit.get(r["id"]) or [],
                    "_reg": reg, "_id": r["id"], "_bd": bdays.get(str(r.get("birth") or "")[5:10], 99)})
    out.sort(key=lambda x: (x["_reg"], x["_id"]), reverse=True)  # как в BILLZ: новые по дате регистрации сверху
    out.sort(key=lambda x: not x["contracts"])  # найден по № договора рассрочки — первым
    if quick == "bday":  # дни рождения — ближайшие сверху
        out.sort(key=lambda x: x["_bd"])
    for o in out:
        o.pop("_reg"); o.pop("_id"); o.pop("_bd")
    mgrs = sorted(({"id": m, "name": manager_name(m)} for m in mgr_ids if manager_name(m)), key=lambda x: x["name"])
    return {"items": out[offset:offset + limit], "total": len(out), "more": len(out) > offset + limit, "mine_n": len(my), "stats": stats,
            "managers": mgrs, "shops": sorted(shops), "companies": [{"id": k, "title": v} for k, v in sorted(co_title.items())]}


def _billz_history(c, r) -> list:
    """Покупки клиента из копии продаж BILLZ (billz_sales), которых ещё нет в ERP (не перенесены) — видны сразу.
    Клиент BILLZ — по billz_id, иначе по номерам телефона (billz_clients). Товары — из скачанного переноса (bx_items)."""
    if shop.company() != shop.billz_company():
        return []
    ids = {r["billz_id"]} if ("billz_id" in r.keys() and r["billz_id"]) else set()
    for ph in (r["phone"], r["phone2"] if "phone2" in r.keys() else None):
        t = shop._tail(ph)
        if len(t) >= 9:
            ids |= {x[0] for x in c.execute("SELECT id FROM billz_clients WHERE phone_tail=?", (t,))}
    ids.discard(None)
    if not ids:
        return []
    q = ",".join("?" * len(ids))
    rows = [dict(x) for x in c.execute(f"SELECT * FROM billz_sales WHERE customer_id IN ({q}) ORDER BY date DESC LIMIT 300", list(ids))]
    have = {x[0] for x in c.execute(f"SELECT billz_order FROM shop_sales WHERE billz_order IN ({','.join('?' * len(rows))})",
                                    [x["order_id"] for x in rows])} if rows else set()
    has_items = bool(c.execute("SELECT 1 FROM sqlite_master WHERE name='bx_items'").fetchone())
    pts = {x["billz_id"]: x["title"] for x in c.execute("SELECT billz_id, title FROM shop_points WHERE billz_id IS NOT NULL")}
    out = []
    for x in rows:
        if x["order_id"] in have:
            continue
        items = []
        if has_items:
            for it in c.execute("SELECT data FROM bx_items WHERE order_id=?", (x["order_id"],)):
                y = json.loads(it[0])
                qn = float(y.get("sold_measurement_value") or 0) - float(y.get("returned_measurement_value") or 0) or float(y.get("sold_measurement_value") or 0) or 1
                g = float(y.get("gross_sales") or 0)
                items.append({"name": y.get("product_name") or y.get("product_base_name") or "", "sku": y.get("product_sku") or "",
                              "price": round(g / qn, 2) if qn else g, "qty": qn})
        typ = x["order_type"] or "SALE"
        total = float(x["total"] or 0)
        gross = float(x["gross"] or 0)
        d = x["date"] or ""
        out.append({"id": x["external_id"] or x["order_id"][:8], "src": "billz", "t": d[:19], "date": _dmy(d), "time": d[11:16],
                    "status": "ok" if typ == "SALE" else "return" if typ == "RETURN" else "exchange",
                    "amount": abs(total), "discount": round(gross - total, 2) if typ == "SALE" and gross > total else 0,
                    "point": pts.get(x["shop_id"]) or x["shop_name"] or "", "seller": x["sellers"] or "", "items": items,
                    "pays": [{"title": pp.get("name") or "—", "amount": pp.get("sum") or 0} for pp in json.loads(x["payments"] or "[]")],
                    "units": x["units"], "note": x["comment"] or "", "loyalty": 0, "bonus": 0, "debt": 0, "contract": "", "token": ""})
    return out


def add_installment(uid: int, cid: int, d: dict):
    """Карточка клиента → «Рассрочки» → «➕ Добавить вручную»: продажа рассрочкой (дата, продавец, договор, способ).
    Бонус — замороженный на 210 дней от даты продажи; не указан — SALE_BONUS_PCT (29%) от суммы. Возвращает (ok, msg)."""
    with core.db() as c:
        r = c.execute("SELECT phone, name FROM shop_clients WHERE id=?", (int(cid),)).fetchone()
    if not r:
        return False, "Клиент не найден."
    try:
        amount = float(str(d.get("amount") or "0").replace(" ", "").replace(",", "."))
        pay_id = int(d.get("pay_id") or 0)
    except (TypeError, ValueError):
        return False, "Проверьте сумму."
    if amount <= 0:
        return False, "Введите сумму рассрочки."
    pt = next((t for t in shop.pay_types() if t["id"] == pay_id and t["kind"] == "nasiya"), None)
    if not pt:
        return False, "Выберите способ рассрочки."
    raw = str(d.get("bonus") if d.get("bonus") is not None else "").replace(" ", "").replace(",", ".")
    try:
        bonus = float(raw) if raw else round(amount * getattr(config, "SALE_BONUS_PCT", 29) / 100)
    except ValueError:
        return False, "Проверьте бонус."
    if bonus < 0 or bonus > amount:
        return False, "Бонус — от 0 до суммы рассрочки."
    ok, msg, sid = shop.create_sale(uid, {
        "phone": r["phone"], "name": r["name"] or "", "amount": amount, "seller_id": d.get("seller_id"),
        "payments": [{"type_id": pay_id, "amount": amount}], "loyalty_on": False, "bonus_mode": "sum", "bonus_value": 0,
        "frozen_bonus": bonus, "contract": str(d.get("contract") or ""), "date": d.get("date") or "", "time": d.get("time") or "",
        "exch_n": d.get("exch_n") or 0, "bonus_got": bool(d.get("bonus_got")),
        "note": "Рассрочка добавлена вручную (карточка клиента)"})
    return ok, (f"📄 Рассрочка добавлена — продажа №{sid}" if ok else msg)


def client(uid: int, cid: int):
    with core.db() as c:
        r = c.execute("SELECT * FROM shop_clients WHERE id=?", (int(cid),)).fetchone()
        m = shop.member(c, int(cid)) if r else None
        if not r or not m:  # клиента нет в этой компании — его карточка в другой компании
            return None
        mine = r["manager_id"] == uid if "manager_id" in r.keys() else False
        sales = ([dict(x) for x in c.execute("SELECT * FROM shop_sales WHERE company_id=? AND client_id=?", (shop.company(), int(cid)))]
                 if mine else _visible_sales(c, uid, "client_id=?", (int(cid),)))
        if not sales and not _owner_view(uid) and not mine:
            return None
        paid = _paid_map(c)
        pts = {p["id"]: p["title"] for p in c.execute("SELECT id, title FROM shop_points")}
        pays = [dict(x) for x in c.execute("SELECT d.*, t.title, t.icon FROM shop_debt_pays d LEFT JOIN shop_pay_types t "
                                            "ON t.id=d.pay_type_id JOIN shop_sales s ON s.id=d.sale_id WHERE d.client_id=? AND s.company_id=? "
                                            "ORDER BY d.id DESC", (int(cid), shop.company()))]
        bot = c.execute(f"SELECT user_id FROM clients WHERE phone LIKE ? AND {_BOT_REAL}", ("%" + shop._tail(r["phone"]),)).fetchone() \
            if shop._tail(r["phone"]) and shop.company() == 1 else None  # XUPING Bonus — клиенты XUPING
        tier = _tier_of(r, *_tier_maps(c))
        plus = None
        if shop.company() == 1:  # уровень Plus: кэшбэк и обмены Plus на покупки (exchanges.py)
            import exchanges
            exchanges.init()
            exchanges.plus_sync(c, int(cid), 1)
            px = c.execute("SELECT id, created_at, COALESCE(exch_total, 0) AS t, COALESCE(exch_used, 0) AS u FROM shop_sales "
                           "WHERE client_id=? AND company_id=1 AND status='ok' AND exch_plus=1", (int(cid),)).fetchall()
            mon = core.now().strftime("%Y-%m")
            plus = {"on": tier in plus_keys(), "pct": shop.plus_pct(),
                    "left": sum(max(0, x["t"] - x["u"]) for x in px if not exchanges.expired(x["created_at"])),
                    "month_given": sum(1 for x in px if x["created_at"][:7] == mon),
                    "month_used": c.execute("SELECT COUNT(*) FROM shop_exch e JOIN shop_sales s ON s.id=e.sale_id WHERE e.client_id=? "
                                            "AND s.exch_plus>=1 AND substr(e.day, 1, 7)=?", (int(cid), mon)).fetchone()[0]}
        bots = {"xuping": bot_check(c, 1)(r), "radi": bot_check(c, 2)(r)}  # карточка: в каком боте есть — по обеим компаниям
        bx = _billz_history(c, r)
        sids = [s["id"] for s in sales]
        items, spay = {}, {}
        for i in range(0, len(sids), 500):
            part = ",".join(map(str, sids[i:i + 500]))
            for it in c.execute(f"SELECT * FROM shop_sale_items WHERE sale_id IN ({part})"):
                items.setdefault(it["sale_id"], []).append({"name": it["name"] or "", "sku": it["sku"] or "", "price": it["price"] or 0, "qty": it["qty"] or 1})
            for pp in c.execute(f"SELECT p.sale_id, p.amount, t.title FROM shop_sale_pay p LEFT JOIN shop_pay_types t ON t.id=p.pay_type_id WHERE p.sale_id IN ({part})"):
                spay.setdefault(pp["sale_id"], []).append({"title": pp["title"] or "—", "amount": pp["amount"] or 0})
        # рассрочки: продажи, оплаченные типом «❄︎ Рассрочка» (Uzum Nasiya, Variant, Iman, Anor Bank) — вкладка «Рассрочки»
        sset = set(sids)
        inst = [dict(x) for x in c.execute(
            "SELECT s.id, s.created_at, s.contract, s.seller_id, s.status, sp.amount, t.title, b.id AS bid, b.amount AS bonus, "
            "COALESCE(s.exch_total, 0) AS ext, COALESCE(s.exch_used, 0) AS exu, COALESCE(s.bonus_got, 0) AS bgot, s.nav_mode, s.freeze_m, "
            "b.unfreeze_at, b.status AS bst FROM shop_sale_pay sp JOIN shop_sales s ON s.id=sp.sale_id JOIN shop_pay_types t "
            "ON t.id=sp.pay_type_id LEFT JOIN shop_bonus b ON b.sale_id=s.id WHERE s.client_id=? AND s.status='ok' AND t.kind='nasiya' "
            "ORDER BY s.created_at DESC, s.id DESC", (int(cid),)) if x["id"] in sset]
        import agreements
        agr = agreements.accepted(c, [x["id"] for x in inst])
    bx_co = shop.company() == shop.billz_company()
    ok = [s for s in sales if s["status"] == "ok"]
    total = sum(s["amount"] - (s["discount"] or 0) for s in ok)
    sales.sort(key=lambda s: (s["created_at"] or "", s["id"]), reverse=True)
    debts = [_debt_row(s, paid, pts, r) for s in ok if (s["debt_amount"] or 0) > 0]
    fb = shop.frozen_bonuses(int(cid))
    nl = notes(int(cid))
    hist = [{"id": s["id"], "src": "billz-erp" if s.get("billz_order") else "erp", "t": s["created_at"] or "", "date": _dmy(s["created_at"]),
             "time": (s["created_at"] or "")[11:16], "status": s["status"], "amount": s["amount"] - (s["discount"] or 0),
             "discount": s["discount"] or 0, "point": pts.get(s["point_id"], ""),
             "seller": core.name(s["seller_id"]) if s["seller_id"] else (s.get("seller_name") or ""),
             "items": items.get(s["id"], []), "pays": spay.get(s["id"], []) + ([{"title": "Баллами", "amount": s["points_spent"]}] if s.get("points_spent") else []),
             "units": None, "note": s.get("note") or "", "loyalty": s["loyalty_amount"] or 0, "bonus": s.get("bonus_amount") or 0,
             "debt": s.get("debt_amount") or 0, "contract": s.get("contract") or "", "token": s["rtoken"] or ""} for s in sales] + bx
    hist.sort(key=lambda h: h["t"], reverse=True)
    # заметки продаж (ERP, перенесённые из BILLZ и из копии продаж BILLZ) — тоже в «Заметки» клиента, с пометкой
    sale_notes = [{"sale": True, "text": h["note"].strip(), "sale_id": str(h["id"]), "src": h["src"], "date": h["date"], "time": h["time"],
                   "point": h.get("point") or "", "seller": h.get("seller") or "", "status": h["status"], "_t": h["t"]}
                  for h in hist if str(h.get("note") or "").strip()]
    for h in hist:
        h.pop("t")
    hok = [h for h in hist if h["status"] == "ok"]
    hret = [h for h in hist if h["status"] == "return"]
    total = sum(h["amount"] for h in hok)
    top = max((h["amount"] for h in hok), default=0)
    pct = m["loyalty_pct"]
    tags = (["XUPING Bonus"] if bot else []) + (["BILLZ"] if ("billz_id" in r.keys() and r["billz_id"] and bx_co) else []) \
        + (["Скрыт"] if m["hidden"] else [])
    return {"top": round(top, 2), "loyalty_pct": pct, "pct_default": shop.plus_pct() if plus and plus["on"] else shop.settings()["loyalty_pct"],
            "plus": plus, "tags": tags,
            "added": _dmy(m["created_at"] or r["created_at"]), "hidden": bool(m["hidden"]),
            "bonus_hist": bonus_history(int(cid)),
            "id": r["id"], "name": r["name"] or "", "phone": r["phone"] or "", "note": nl[0]["text"] if nl else "", "notes": nl,
            "all_notes": _merge_notes(nl, sale_notes),
            "since": _dmy(r["created_at"]), "in_bot": bool(bot), "bots": bots, "erp_trial": bool("erp_trial" in r.keys() and r["erp_trial"]),
            "silver_offer": bool("silver_offer" in r.keys() and r["silver_offer"]), "birth": r["birth"] or "",
            "gender": r["gender"] or "", "phone2": r["phone2"] or "",
            "cf": {k: (r["cf_" + k] if "cf_" + k in r.keys() else "") or "" for k, _t, _i in CF_KEYS},
            "points": shop.loyalty_balance(int(cid)), "frozen": sum(b["amount"] for b in fb),
            "frozen_list": _frozen_list(fb),
            "inst": [{"id": x["id"], "date": _dmy(x["created_at"]), "contract": x["contract"] or "", "amount": x["amount"] or 0,
                      "pay": x["title"] or "", "seller": core.name(x["seller_id"]) if x["seller_id"] else "",
                      "bonus": x["bonus"] or 0, "until": _dmy(x["unfreeze_at"]) if x["unfreeze_at"] else "",
                      "bst": x["bst"] or "", "ext": x["ext"], "exu": x["exu"],
                      "bgot": bool(x["bgot"] or x["bst"] in ("released", "given")),
                      "nv": __import__("exchanges").nav_on(x["nav_mode"]), "nvm": x["nav_mode"], "fm": x["freeze_m"] or 7,
                      "ag": (_dmy(agr[x["id"]]["accepted_at"]) + " " + agr[x["id"]]["accepted_at"][11:16]) if x["id"] in agr else ""} for x in inst],
            "bonus_pct_default": getattr(config, "SALE_BONUS_PCT", 29),
            "manager_id": r["manager_id"], "manager": manager_name(r["manager_id"]),
            "tier": tier_info(tier), "tiers": [tier_info(k) for k in config.CLIENT_TIERS],
            "count": len(hok), "total": round(total, 2), "avg": round(total / len(hok), 2) if hok else 0,
            "last": hok[0]["date"] if hok else "", "first": hok[-1]["date"] if hok else "",
            "returns": {"n": len(hret), "sum": round(sum(h["amount"] for h in hret), 2)}, "history": hist[:300],
            "billz_n": len(bx),
            "debt": round(sum(d["left"] for d in debts), 2),
            "sales": [{"id": s["id"], "date": _dmy(s["created_at"]), "time": s["created_at"][11:16], "status": s["status"],
                       "amount": s["amount"] - (s["discount"] or 0), "point": pts.get(s["point_id"], ""),
                       "seller": core.name(s["seller_id"]) if s["seller_id"] else (s.get("seller_name") or ""), "billz": bool(s.get("billz_order")), "loyalty": s["loyalty_amount"] or 0,
                       "token": s["rtoken"] or ""} for s in sales[:100]],
            "debts": debts,
            "pays": [{"id": p["id"], "sale_id": p["sale_id"], "amount": p["amount"], "date": _dmy(p["created_at"]),
                      "time": p["created_at"][11:16], "type": f"{p['icon'] or ''} {p['title'] or ''}".strip() or ("🔁 BILLZ" if "BILLZ" in (p["note"] or "") else "—"),
                      "by": core.name(p["by_uid"]) if p["by_uid"] else
                      ((p["note"] or "").replace("Погашение в ", "") if p.get("billz_tx") else "")} for p in pays]}


# ---------- бонусы клиента: баланс баллов, замороженные бонусы, свой % (владелец или право «Менять бонусы клиентов») ----------
LOY_KIND = {"earn": "Баллы за покупку", "spend": "Оплата баллами", "bonus": "Бонус за покупку", "release": "Разморожен бонус",
            "adjust": "Изменено вручную", "to_frozen": "В замороженный (по договору)", "billz_bonus": "Бонус BILLZ (рассрочка)",
            "dum": "Хвост (dum) в баллы", "import": "Перенос из BILLZ", "expire": "Сгорели баллы"}


def _blog(c, cid, kind, text, amount, uid):
    c.execute("CREATE TABLE IF NOT EXISTS shop_bonus_log(id INTEGER PRIMARY KEY, client_id INTEGER, kind TEXT, text TEXT, "
              "amount REAL, by_uid INTEGER, created_at TEXT)")
    if "company_id" not in {r[1] for r in c.execute("PRAGMA table_info(shop_bonus_log)")}:
        c.execute("ALTER TABLE shop_bonus_log ADD COLUMN company_id INTEGER")
    c.execute("INSERT INTO shop_bonus_log(client_id, kind, text, amount, by_uid, created_at, company_id) VALUES(?, ?, ?, ?, ?, ?, ?)",
              (cid, kind, text, amount, uid, core.now().strftime(core.FMT), shop.company()))


def _sum(v) -> str:
    return f"{v:,.0f}".replace(",", " ")


def bonus_history(cid: int) -> list:
    """Все движения баллов клиента + ручные изменения замороженных бонусов и процента — новые сверху."""
    with core.db() as c:
        co = shop.company()
        rows = [dict(r) for r in c.execute("SELECT * FROM shop_loyalty WHERE client_id=? AND COALESCE(company_id, 1)=? ORDER BY id DESC LIMIT 300",
                                           (cid, co))]
        logs = [dict(r) for r in c.execute("SELECT * FROM shop_bonus_log WHERE client_id=? AND kind<>'points' AND COALESCE(company_id, 1)=? "
                                           "ORDER BY id DESC LIMIT 100", (cid, co))] \
            if c.execute("SELECT 1 FROM sqlite_master WHERE name='shop_bonus_log'").fetchone() else []
    out = [{"t": r["created_at"] or "", "date": _dmy(r["created_at"]), "time": (r["created_at"] or "")[11:16], "amount": r["amount"],
            "title": LOY_KIND.get(r["kind"], r["kind"] or ""), "kind": r["kind"], "sale_id": r["sale_id"], "note": r["note"] or "",
            "by": core.name(r["by_uid"]) if r.get("by_uid") else ""} for r in rows]
    out += [{"t": g["created_at"] or "", "date": _dmy(g["created_at"]), "time": (g["created_at"] or "")[11:16], "amount": None,
             "title": g["text"], "kind": g["kind"], "sale_id": None, "note": "", "by": core.name(g["by_uid"]) if g["by_uid"] else ""} for g in logs]
    out.sort(key=lambda x: x["t"], reverse=True)
    for o in out:
        o.pop("t")
    return out


def set_points(uid: int, cid: int, mode: str, value, reason: str = ""):
    """Баланс баллов: mode «set» — поставить ровно эту сумму, «add» — прибавить (минус — отнять)."""
    if not shop.can(uid, "bonus_edit"):
        return False, "Менять бонусы может только владелец (или кому он дал доступ в Настройках)."
    try:
        v = round(float(str(value).replace(" ", "").replace(",", ".")), 2)
    except (TypeError, ValueError):
        return False, "Введите сумму."
    reason = re.sub(r"\s+", " ", str(reason or "")).strip()[:200]
    with core.db() as c:
        if not c.execute("SELECT 1 FROM shop_clients WHERE id=?", (int(cid),)).fetchone():
            return False, "Клиент не найден."
        bal = round(c.execute("SELECT COALESCE(SUM(amount), 0) FROM shop_loyalty WHERE client_id=? AND COALESCE(company_id, 1)=?",
                              (int(cid), shop.company())).fetchone()[0], 2)
        delta = round(v - bal, 2) if mode == "set" else v
        if mode == "set" and v < 0:
            return False, "Баланс не может быть меньше нуля."
        if bal + delta < -0.005:
            return False, f"Нельзя отнять больше, чем есть: у клиента {_sum(bal)}."
        if abs(delta) < 0.005:
            return False, "Баланс не изменился."
        note = f"было {_sum(bal)} → стало {_sum(bal + delta)}" + (f" · {reason}" if reason else "")
        c.execute("INSERT INTO shop_loyalty(client_id, amount, kind, note, by_uid, created_at, company_id) VALUES(?, ?, 'adjust', ?, ?, ?, ?)",
                  (int(cid), delta, note, uid, core.now().strftime(core.FMT), shop.company()))
        if delta > 0 and shop.company() == 1:  # баллы увеличены вручную — поздравление клиенту в XUPING Bonus
            try:
                import erp_testbot
                erp_testbot.notify_bonus_up(c, int(cid), "points_up", add=_sum(delta), bal=_sum(bal + delta))
            except Exception:  # noqa: BLE001
                logging.exception("баллы увеличены: сообщение клиенту")
    return True, f"✅ Баланс: {_sum(bal + delta)}"


def set_pct(uid: int, cid: int, value):
    """Свой % баллов клиента (пусто — как в настройках). Кассе подставляется при продаже этому клиенту."""
    if not shop.can(uid, "bonus_edit"):
        return False, "Менять бонусы может только владелец."
    v = None
    if str(value if value is not None else "").strip() != "":
        try:
            v = round(float(str(value).replace(",", ".")), 2)
        except (TypeError, ValueError):
            return False, "Введите процент."
        if not 0 <= v <= 100:
            return False, "Процент — от 0 до 100."
    with core.db() as c:
        old = c.execute("SELECT loyalty_pct FROM shop_client_co WHERE client_id=? AND company_id=?", (int(cid), shop.company())).fetchone()
        if not old:
            return False, "Клиент не найден."
        c.execute("UPDATE shop_client_co SET loyalty_pct=? WHERE client_id=? AND company_id=?", (v, int(cid), shop.company()))
        d = shop.settings()["loyalty_pct"]
        f = lambda x: f"{x:g}%" if x is not None else f"как у всех ({d:g}%)"
        _blog(c, int(cid), "pct", f"Процент баллов: {f(old[0])} → {f(v)}", None, uid)
        if shop.company() == 1:  # XUPING: кэшбэк вырос — сообщить клиенту в XUPING Bonus
            try:
                import erp_testbot
                erp_testbot.notify_cashback_up(c, int(cid), old[0], v)
            except Exception:
                logging.exception("XUPING Bonus: сообщение о кэшбэке")
    return True, "✅ Процент сохранён"


def frozen_edit(uid: int, bonus_id: int, op: str, amount=None, reason: str = ""):
    """Замороженный бонус: op «amount» — изменить сумму, «cancel» — отменить. Разморозка — shop.unfreeze."""
    if not shop.can(uid, "bonus_edit"):
        return False, "Менять бонусы может только владелец."
    reason = re.sub(r"\s+", " ", str(reason or "")).strip()[:200]
    with core.db() as c:
        b = c.execute("SELECT * FROM shop_bonus WHERE id=? AND status='frozen'", (int(bonus_id),)).fetchone()
        if not b:
            return False, "Бонус уже разморожен или не найден."
        tail = f" (продажа №{b['sale_id']})" + (f" · {reason}" if reason else "")
        if op == "cancel":
            c.execute("UPDATE shop_bonus SET status='cancelled', released_at=?, released_by=? WHERE id=?",
                      (core.now().strftime(core.FMT), uid, b["id"]))
            _blog(c, b["client_id"], "frozen", f"Отменён замороженный бонус {_sum(b['amount'])}" + tail, -b["amount"], uid)
            return True, "Бонус отменён"
        try:
            v = round(float(str(amount).replace(" ", "").replace(",", ".")), 2)
        except (TypeError, ValueError):
            return False, "Введите сумму."
        if v <= 0:
            return False, "Сумма больше нуля (или нажмите «Отменить бонус»)."
        c.execute("UPDATE shop_bonus SET amount=? WHERE id=?", (v, b["id"]))
        _blog(c, b["client_id"], "frozen", f"Замороженный бонус: {_sum(b['amount'])} → {_sum(v)}" + tail, v - b["amount"], uid)
    return True, "✅ Сумма бонуса изменена"


def delete_client(uid: int, cid: int):
    """Удалить клиента (только владелец). Есть продажи — только скрыть из списка: история продаж и отчёты не ломаются."""
    if shop.staff_row(uid).get("role") != "owner":
        return False, "Удалять клиентов может только владелец."
    with core.db() as c:
        r = c.execute("SELECT * FROM shop_clients WHERE id=?", (int(cid),)).fetchone()
        co = shop.company()
        if not r or not shop.member(c, r["id"]):
            return False, "Клиент не найден."
        # удаляется только из этой компании: в другой компании у клиента своя карточка
        if c.execute("SELECT 1 FROM shop_sales WHERE client_id=? AND company_id=? LIMIT 1", (r["id"], co)).fetchone():
            c.execute("UPDATE shop_client_co SET hidden=1 WHERE client_id=? AND company_id=?", (r["id"], co))
            return True, "Клиент скрыт из списка (у него есть продажи). Купит снова — появится."
        for t in ("shop_client_notes", "shop_loyalty", "shop_bonus"):
            c.execute(f"DELETE FROM {t} WHERE client_id=? AND COALESCE(company_id, 1)=?", (r["id"], co))
        c.execute("DELETE FROM shop_client_co WHERE client_id=? AND company_id=?", (r["id"], co))
        if not c.execute("SELECT 1 FROM shop_client_co WHERE client_id=?", (r["id"],)).fetchone() and \
                not c.execute("SELECT 1 FROM shop_sales WHERE client_id=? LIMIT 1", (r["id"],)).fetchone():
            c.execute("DELETE FROM shop_clients WHERE id=?", (r["id"],))  # больше ни в одной компании — удалить совсем
    return True, "🗑 Клиент удалён"


def bulk(uid: int, ids: list, op: str, value=None, key: str = ""):
    """Клиенты → «Действия» (массово): поле клиента (cf), менеджер, % баллов, удалить / скрыть. ids — уже отобранные
    фильтром списка (clients); здесь — только те, кто есть в этой компании. Права — как у такого же действия по одному."""
    try:
        ids = sorted({int(x) for x in ids or []})
    except (TypeError, ValueError):
        return False, "Неверный список клиентов."
    if not ids:
        return False, "Нет клиентов для действия."
    me = shop.staff_row(uid)
    owner = me.get("role") == "owner"
    with core.db() as c:
        mem = {r[0] for r in c.execute("SELECT client_id FROM shop_client_co WHERE company_id=?", (shop.company(),))}
    ids = [i for i in ids if i in mem]
    n = len(ids)
    if op == "cf":
        if not ({"sell", "settings"} & set(me.get("perms", []))):
            return False, "Нет права менять клиентов."
        if key not in {k for k, _t, _i in CF_KEYS}:
            return False, "Неизвестное поле."
        v = re.sub(r"\s+", " ", str(value or "")).strip()[:40] or None
        with core.db() as c:
            for i in range(0, n, 500):
                part = ids[i:i + 500]
                c.execute(f"UPDATE shop_clients SET cf_{key}=? WHERE id IN ({','.join('?' * len(part))})", (v, *part))
        return True, f"✅ Изменено у {n} клиентов"
    if op == "manager":
        if not owner:
            return False, "Менеджера назначает только владелец."
        try:
            mid = int(value or 0) or None
        except (TypeError, ValueError):
            return False, "Неверный менеджер."
        with core.db() as c:
            for i in range(0, n, 500):
                part = ids[i:i + 500]
                c.execute(f"UPDATE shop_clients SET manager_id=? WHERE id IN ({','.join('?' * len(part))})", (mid, *part))
        return True, f"✅ Менеджер назначен {n} клиентам"
    if op == "pct":
        if not shop.can(uid, "bonus_edit"):
            return False, "Менять бонусы может только владелец."
        ok_n = 0
        for i in ids:
            ok, msg = set_pct(uid, i, value)
            if not ok and ok_n == 0 and msg in ("Введите процент.", "Процент — от 0 до 100."):
                return False, msg
            ok_n += ok
        return True, f"✅ Процент баллов изменён у {ok_n} клиентов"
    if op == "delete":
        if not owner:
            return False, "Удалять клиентов может только владелец."
        gone = hid = 0
        for i in ids:
            ok, msg = delete_client(uid, i)
            if ok:
                hid += msg.startswith("Клиент скрыт")
                gone += not msg.startswith("Клиент скрыт")
        return True, f"🗑 Удалено: {gone}, скрыто (есть продажи): {hid}"
    return False, "Неизвестное действие."


def _cf_save(c, cid: int, d: dict) -> None:
    cf = d.get("cf")
    if not isinstance(cf, dict):
        return
    for k, _t, _i in CF_KEYS:
        if k in cf:
            v = re.sub(r"\s+", " ", str(cf.get(k) or "")).strip()[:40]
            c.execute(f"UPDATE shop_clients SET cf_{k}=? WHERE id=?", (v or None, cid))


def save_client(uid: int, d: dict):
    """Новый клиент или правка (имя, номер, заметка). Правит тот, кто вводит продажи, или владелец."""
    me = shop.staff_row(uid)
    if not ({"sell", "settings"} & set(me.get("perms", []))):
        return False, "Нет права менять клиентов.", None
    name = str(d.get("name") or "").strip()[:80]
    phone = shop._phone(d.get("phone"))
    note = str(d.get("note") or "").strip()[:1000]
    birth = shop.birth_iso(d.get("birth"))
    if len(shop._tail(phone)) < 9:
        return False, "Введите номер полностью.", None
    if not d.get("id") and not name:
        return False, "Введите имя.", None
    cf_in = d.get("cf") if isinstance(d.get("cf"), dict) else {}
    if (not d.get("id") or "cf" in d) and not str(cf_in.get("city") or "").strip():
        return False, "Выберите город.", None  # имя, номер и город — обязательны; дата рождения — по желанию
    gender = d.get("gender") if d.get("gender") in ("m", "f") else ""
    phone2 = shop._phone(d.get("phone2")) if str(d.get("phone2") or "").strip(" +998") else ""
    if phone2 and len(shop._tail(phone2)) < 9:
        return False, "Второй номер введите полностью.", None
    if phone2 and shop._tail(phone2) == shop._tail(phone):
        phone2 = ""
    with core.db() as c:
        if phone2:
            t2 = "%" + shop._tail(phone2)
            busy = c.execute("SELECT id FROM shop_clients WHERE (phone LIKE ? OR phone2 LIKE ?) AND id<>?",
                             (t2, t2, int(d.get("id") or 0))).fetchone()
            if busy:
                return False, "Второй номер уже у другого клиента.", None
        other = c.execute("SELECT id FROM shop_clients WHERE phone LIKE ? OR phone2 LIKE ?",
                          ("%" + shop._tail(phone), "%" + shop._tail(phone))).fetchone()
        mgr = None
        if "manager_id" in d and me.get("role") == "owner":  # менеджера клиента назначает только владелец
            try:
                mgr = int(d.get("manager_id") or 0) or 0
            except (TypeError, ValueError):
                mgr = 0
        if d.get("id"):
            cid = int(d["id"])
            if mgr is not None:
                c.execute("UPDATE shop_clients SET manager_id=? WHERE id=?", (mgr or None, cid))
            if not c.execute("SELECT 1 FROM shop_clients WHERE id=?", (cid,)).fetchone() or not shop.member(c, cid):
                return False, "Клиент не найден.", None
            if other and other["id"] != cid:
                return False, "Этот номер уже у другого клиента.", None
            c.execute("UPDATE shop_clients SET name=?, phone=?, birth=COALESCE(NULLIF(?, ''), birth), gender=?, phone2=? "
                      "WHERE id=?", (name or None, phone, birth, gender or None, phone2 or None, cid))  # заметки — во вкладке «Заметки»
            _cf_save(c, cid, d)
            return True, "✅ Клиент сохранён", cid
        if other and shop.member(c, other["id"]):
            return False, "Клиент с этим номером уже есть.", other["id"]
        if other:  # человек есть только в другой компании — здесь заводим ему свою карточку (имя, номер — общие)
            cid = other["id"]
            shop.add_member(c, cid)
            c.execute("UPDATE shop_clients SET name=COALESCE(NULLIF(name, ''), ?), birth=COALESCE(birth, NULLIF(?, '')), "
                      "gender=COALESCE(gender, ?), phone2=COALESCE(phone2, ?) WHERE id=?", (name or None, birth, gender or None, phone2 or None, cid))
        else:
            cid = shop._client_id(c, phone, name)
            c.execute("UPDATE shop_clients SET note=?, birth=?, gender=?, phone2=? WHERE id=?",
                      (note, birth, gender or None, phone2 or None, cid))
        _cf_save(c, cid, d)
        if note:  # заметка при создании — первая в списке заметок
            c.execute("INSERT INTO shop_client_notes(client_id, text, by_uid, src, created_at, company_id) VALUES(?, ?, ?, 'erp', ?, ?)",
                      (cid, note, uid, core.now().strftime(core.FMT), shop.company()))
        if mgr is not None:
            c.execute("UPDATE shop_clients SET manager_id=? WHERE id=?", (mgr or None, cid))
    return True, "✅ Клиент добавлен", cid


# ---------- долги и погашения ----------

def _debt_row(s, paid, pts, cl=None) -> dict:
    amt = s["debt_amount"] or 0
    p = paid.get(s["id"]) or 0
    left = round(max(0, amt - p), 2)
    due = s.get("debt_due") or (s["created_at"][:10] if s.get("created_at") else "")
    today = core.now().strftime("%Y-%m-%d")
    state = "paid" if left < 0.5 else "overdue" if due and due < today else "partial" if p > 0.5 else "open"
    d = {"has_due": bool(s.get("debt_due")), "point_id": s.get("point_id"), "sale_id": s["id"], "client_id": s["client_id"], "amount": amt, "paid": round(p, 2), "left": left, "due": _dmy(due),
         "due_iso": due, "state": state, "date": _dmy(s["created_at"]), "created": s.get("created_at") or "", "point": pts.get(s["point_id"], "")}
    if cl is not None:
        d["name"], d["phone"] = cl["name"] or "", cl["phone"] or ""
    return d


def _debt_f_ok(r, cl, f, today, soon) -> bool:
    """Доп. фильтры «Долги клиентов»: магазин, поля клиента (чей клиент, город, тип магазина), срок, сумма долга от–до."""
    if f.get("point") and str(r.get("point_id") or "") != str(f["point"]):
        return False
    for k in ("owner", "city", "shop"):
        v = f.get(k)
        cv = cl.get("cf_" + k) or ""
        if v and (cv if v == "-" else cv != v):
            return False
    due = f.get("due")
    if due == "nodue" and r["has_due"]:
        return False
    if due == "soon" and not (r["state"] != "paid" and r["has_due"] and today <= r["due_iso"] <= soon):
        return False
    try:
        lo, hi = float(f.get("min") or 0), float(f.get("max") or 0)
    except (TypeError, ValueError):
        lo = hi = 0
    v = r["amount"] if r["state"] == "paid" else r["left"]
    return not (lo and v < lo) and not (hi and v > hi)


def _debt_narrow(rows, cls, q="", f=None):
    """Поиск + доп. фильтры «Долгов» (одинаково для списка и цифр справа)."""
    if q:
        rows = [r for r in rows if q in f"{r['name']} {r['phone']} {r['point']} {r['sale_id']}".lower()]
    f = {k: v for k, v in (f or {}).items() if v not in (None, "", 0)} if isinstance(f, dict) else {}
    if f:
        today = core.now().strftime("%Y-%m-%d")
        soon = (core.now() + timedelta(days=7)).strftime("%Y-%m-%d")
        rows = [r for r in rows if _debt_f_ok(r, cls.get(r["client_id"]) or {}, f, today, soon)]
    return rows


def debts(uid: int, flt: str = "all", q: str = "", offset: int = 0, limit: int = 300, f: dict = None) -> dict:
    """flt: all — все непогашенные и погашенные, overdue — просроченные, open — не погашенные, partial — частично, paid — погашенные.
    f — доп. фильтры: point, owner / city / shop ("-" — не указано), due (soon — оплата в ближайшие 7 дней, nodue — без срока), min / max."""
    q = str(q or "").strip().lower()
    with core.db() as c:
        sales = _visible_sales(c, uid, "status='ok' AND debt_amount>0")
        paid = _paid_map(c)
        pts = {p["id"]: p["title"] for p in c.execute("SELECT id, title FROM shop_points")}
        cls = {r["id"]: dict(r) for r in c.execute("SELECT * FROM shop_clients")}
    rows = [_debt_row(s, paid, pts, cls.get(s["client_id"], {"name": "", "phone": ""})) for s in sales]
    if flt == "overdue":
        rows = [r for r in rows if r["state"] == "overdue"]
    elif flt == "open":
        rows = [r for r in rows if r["state"] != "paid"]
    elif flt == "partial":
        rows = [r for r in rows if r["state"] != "paid" and r["paid"] > 0.5]
    elif flt == "paid":
        rows = [r for r in rows if r["state"] == "paid"]
    rows = _debt_narrow(rows, cls, q, f)
    rows.sort(key=lambda r: (r["created"], r["sale_id"]), reverse=True)  # как в BILLZ: сверху самые новые по дате выдачи
    open_rows = [r for r in rows if r["state"] != "paid"]
    offset, limit = max(0, int(offset or 0)), max(1, min(5000, int(limit or 300)))
    return {"items": rows[offset:offset + limit], "n": len(rows), "offset": offset, "limit": limit, "left": round(sum(r["left"] for r in open_rows), 2), "count": len(open_rows),
            "overdue": round(sum(r["left"] for r in open_rows if r["state"] == "overdue"), 2)}


def debt_stats(uid: int, f: dict = None, q: str = "") -> dict:
    """Статистика долгов (как в BILLZ): всего выдано в долг, погашено, осталось; должники; погашенные / непогашенные / просроченные.
    f / q — те же фильтры и поиск, что в списке «Долгов»: цифры считаются по выбранному."""
    q = str(q or "").strip().lower()
    with core.db() as c:
        sales = _visible_sales(c, uid, "status='ok' AND debt_amount>0")
        paid = _paid_map(c)
        pts = {p["id"]: p["title"] for p in c.execute("SELECT id, title FROM shop_points")} if (f or q) else {}
        cls = {r["id"]: dict(r) for r in c.execute("SELECT * FROM shop_clients")} if (f or q) else {}
    rows = [_debt_row(s, paid, pts, cls.get(s["client_id"], {"name": "", "phone": ""}) if (f or q) else None) for s in sales]
    if f or q:
        rows = _debt_narrow(rows, cls, q, f)
    total = round(sum(r["amount"] for r in rows), 2)
    repaid = round(sum(r["paid"] for r in rows), 2)
    open_rows = [r for r in rows if r["state"] != "paid"]
    return {"total": total, "repaid": repaid, "left": round(sum(r["left"] for r in open_rows), 2),
            "debtors": len({r["client_id"] for r in open_rows}),
            "paid_n": len(rows) - len(open_rows), "open_n": len(open_rows),
            "overdue_n": sum(1 for r in open_rows if r["state"] == "overdue"),
            "overdue": round(sum(r["left"] for r in open_rows if r["state"] == "overdue"), 2)}


def repayments(uid: int, day_from: str = None, day_to: str = None) -> dict:
    t = core.now().strftime("%Y-%m-%d")
    day_from = day_from or (core.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    day_to = day_to or t
    with core.db() as c:
        ok_ids = {s["id"] for s in _visible_sales(c, uid, "debt_amount>0")}
        rows = [dict(r) for r in c.execute(
            "SELECT d.*, t.title, t.icon, sc.name, sc.phone FROM shop_debt_pays d LEFT JOIN shop_pay_types t ON t.id=d.pay_type_id "
            "LEFT JOIN shop_clients sc ON sc.id=d.client_id WHERE substr(d.created_at, 1, 10) BETWEEN ? AND ? ORDER BY d.created_at DESC, d.id DESC",
            (day_from, day_to))]
    rows = [r for r in rows if r["sale_id"] in ok_ids]
    items = [{"id": r["id"], "sale_id": r["sale_id"], "client_id": r["client_id"], "name": r["name"] or "", "phone": r["phone"] or "",
              "amount": r["amount"], "type": f"{r['icon'] or ''} {r['title'] or ''}".strip() or ("🔁 BILLZ" if "BILLZ" in (r["note"] or "") else "—"), "date": _dmy(r["created_at"]),
              "time": r["created_at"][11:16], "by": core.name(r["by_uid"]) if r["by_uid"] else "", "note": r["note"] or ""}
             for r in rows]
    return {"items": items, "total": round(sum(r["amount"] for r in rows), 2), "from": day_from, "to": day_to}


def repay(uid: int, d: dict):
    """Погасить долг: одной продажи (sale_id) или клиента целиком (client_id — сначала самые старые). Можно частично."""
    if not shop.can(uid, "debts"):
        return False, "Нет права принимать погашения долгов."
    try:
        amount = shop._num(d.get("amount"))
        ptype = int(d.get("pay_type_id") or 0)
    except (TypeError, ValueError):
        return False, "Проверьте сумму."
    if amount <= 0:
        return False, "Введите сумму погашения."
    types = {t["id"]: t for t in shop.pay_types()}
    if ptype not in types or types[ptype]["kind"] == "debt":
        return False, "Выберите, чем клиент платит."
    note = str(d.get("note") or "").strip()[:200]
    now = core.now().strftime(core.FMT)
    with core.db() as c:
        if d.get("sale_id"):
            sales = _visible_sales(c, uid, "id=? AND status='ok' AND debt_amount>0", (int(d["sale_id"]),))
        elif d.get("client_id"):
            sales = _visible_sales(c, uid, "client_id=? AND status='ok' AND debt_amount>0 ORDER BY COALESCE(debt_due, created_at), id",
                                   (int(d["client_id"]),))
        else:
            return False, "Не выбран долг."
        paid = _paid_map(c)
        open_ = [(s, round(s["debt_amount"] - (paid.get(s["id"]) or 0), 2)) for s in sales]
        open_ = [(s, left) for s, left in open_ if left >= 0.5]
        total_left = sum(left for _, left in open_)
        if not open_:
            return False, "Долга нет — уже погашен."
        if amount > total_left + 0.5:
            return False, f"Долг только {total_left:,.0f} — больше принять нельзя.".replace(",", " ")
        rest = amount
        for s, left in open_:
            if rest < 0.5:
                break
            part = round(min(rest, left), 2)
            c.execute("INSERT INTO shop_debt_pays(sale_id, client_id, amount, pay_type_id, by_uid, note, created_at) "
                      "VALUES(?, ?, ?, ?, ?, ?, ?)", (s["id"], s["client_id"], part, ptype, uid, note, now))
            if part >= left - 0.5:  # долг по продаже закрыт — KPI продавца больше не ждёт
                c.execute("UPDATE shop_sales SET kpi_mode='now' WHERE id=? AND kpi_mode='pending'", (s["id"],))
            rest -= part
    left_after = total_left - amount
    try:  # клиенту в тестовый бот: оплата принята, сколько осталось
        import erp_testbot
        erp_testbot.notify_repay(open_[0][0]["client_id"], amount, open_[0][0]["company_id"])
    except Exception:  # noqa: BLE001
        logging.exception("ERP: сообщение клиенту о погашении")
    return True, ("✅ Долг погашен полностью" if left_after < 0.5 else
                  f"✅ Принято {amount:,.0f}. Осталось {left_after:,.0f}".replace(",", " "))


def debt_card(uid: int, sale_id: int) -> dict:
    """Окно долга (как в BILLZ): сумма / погашено / остаток, история погашений, детали долга."""
    with core.db() as c:
        rows = _visible_sales(c, uid, "id=? AND debt_amount>0", (int(sale_id),))
        if not rows:
            return {"ok": False, "msg": "Долг не найден."}
        s = rows[0]
        cl = dict(c.execute("SELECT * FROM shop_clients WHERE id=?", (s["client_id"],)).fetchone() or {}) if s["client_id"] else {}
        pt = c.execute("SELECT title FROM shop_points WHERE id=?", (s["point_id"],)).fetchone() if s.get("point_id") else None
        pays = [dict(r) for r in c.execute(
            "SELECT d.*, t.title, t.icon FROM shop_debt_pays d LEFT JOIN shop_pay_types t ON t.id=d.pay_type_id "
            "WHERE d.sale_id=? ORDER BY d.created_at DESC, d.id DESC", (int(sale_id),))]
        paid = _paid_map(c)
    r = _debt_row(s, paid, {s.get("point_id"): pt[0] if pt else ""}, {"name": cl.get("name") or "", "phone": cl.get("phone") or ""})
    hist = [{"amount": p["amount"], "date": _dmy(p["created_at"]), "time": (p["created_at"] or "")[11:16],
             "type": f"{p['icon'] or ''} {p['title'] or ''}".strip() or ("🔁 BILLZ" if "BILLZ" in (p["note"] or "") else "—"),
             "by": core.name(p["by_uid"]) if p["by_uid"] else "", "note": p["note"] or ""} for p in pays]
    r.update(ok=True, history=hist, sale_amount=s.get("amount") or 0, created_time=(s.get("created_at") or "")[11:16],
             seller=core.name(s["seller_id"]) if s.get("seller_id") else "", cashier=core.name(s["cashier_id"]) if s.get("cashier_id") else "",
             note=s.get("note") or "", can_pay=shop.can(uid, "debts"), can_edit=_owner_view(uid) or shop.can(uid, "debts"))
    return r


def set_due(uid: int, sale_id: int, due: str):
    if not _owner_view(uid) and not shop.can(uid, "debts"):
        return False, "Нет права."
    try:
        from datetime import datetime
        datetime.strptime(str(due), "%Y-%m-%d")
    except ValueError:
        return False, "Неверная дата."
    with core.db() as c:
        if not _visible_sales(c, uid, "id=? AND debt_amount>0", (int(sale_id),)):
            return False, "Долг не найден."
        c.execute("UPDATE shop_sales SET debt_due=? WHERE id=?", (due, int(sale_id)))
    return True, "📅 Срок изменён"


# ---------- отчёты ----------

def report(uid: int, kind: str, day_from: str = None, day_to: str = None, point_id=None) -> dict:
    rows = shop.sales_list(uid, day_from, day_to, limit=100000, point_id=point_id)
    ok = [r for r in rows if r["status"] == "ok"]
    act = [r for r in rows if r["status"] in ("ok", "repay")]  # погашения долгов — деньги в день погашения
    net = shop.sale_net
    if kind == "items":
        agg = {}
        free = {"qty": 0, "sum": 0}
        for r in ok:
            items = r.get("items") or []
            isum = sum(i["price"] * i["qty"] for i in items)
            k = net(r) / r["amount"] if r["amount"] else 1  # скидка и часть «в долг» — пропорционально на товары
            for i in items:
                key = i["sku"] or i["name"]
                a = agg.setdefault(key, {"name": i["name"], "sku": i["sku"], "qty": 0, "sum": 0, "n": 0})
                a["qty"] += i["qty"]
                a["sum"] += i["price"] * i["qty"] * k
                a["n"] += 1
            if r["amount"] - isum > 0.5:  # продажа суммой без товара
                free["qty"] += 1
                free["sum"] += (r["amount"] - isum) * k
        items = sorted(agg.values(), key=lambda a: -a["sum"])
        repaid = round(sum(r["amount"] for r in rows if r["status"] == "repay"), 2)
        return {"items": items[:500], "free": free, "repaid": repaid,
                "total": round(sum(a["sum"] for a in items) + free["sum"] + repaid, 2), "qty": sum(a["qty"] for a in items)}
    if kind == "sellers":
        agg = {}
        with core.db() as c:
            paid = _paid_map(c)
        for r in act:
            a = agg.setdefault(r["seller_id"], {"name": r["seller"], "n": 0, "sum": 0, "loyalty": 0, "debt": 0, "repaid": 0, "clients": set()})
            if net(r) >= 0.5:
                a["n"] += 1
            a["sum"] += net(r)
            a["loyalty"] += r["loyalty_amount"] or 0
            if r["status"] == "ok":  # ещё не оплаченная часть «в долг»
                a["debt"] += max(0, (r["debt_amount"] or 0) - (paid.get(r["id"]) or 0))
            if r["status"] == "repay":
                a["repaid"] += r["amount"]
            a["clients"].add(r["client_id"])
        out = [{"name": a["name"], "count": a["n"], "total": round(a["sum"], 2), "avg": round(a["sum"] / a["n"], 2) if a["n"] else 0,
                "loyalty": a["loyalty"], "debt": a["debt"], "repaid": round(a["repaid"], 2), "clients": len(a["clients"])}
               for a in agg.values()]
        return {"items": sorted(out, key=lambda a: -a["total"])}
    if kind == "clients":
        agg = {}
        for r in act:
            a = agg.setdefault(r["client_id"], {"id": r["client_id"], "name": r["client_name"] or "", "phone": r["client_phone"] or "",
                                                "n": 0, "sum": 0})
            if r["status"] == "ok":
                a["n"] += 1
            a["sum"] += net(r)
        out = [{"id": a["id"], "name": a["name"], "phone": a["phone"], "count": a["n"], "total": round(a["sum"], 2),
                "avg": round(a["sum"] / a["n"], 2) if a["n"] else 0} for a in agg.values()]
        out.sort(key=lambda a: -a["total"])
        with core.db() as c:
            first = {r[0]: r[1] for r in c.execute("SELECT client_id, MIN(created_at) FROM shop_sales WHERE status='ok' AND company_id=? "
                                                     "GROUP BY client_id", (shop.company(),))}
        start = (day_from or core.now().strftime("%Y-%m-%d"))
        new = sum(1 for a in out if (first.get(a["id"]) or "")[:10] >= start)
        return {"items": out[:300], "count": len(out), "new": new, "repeat": len(out) - new}
    # сводный
    s = shop.summary(rows)
    tiers = None
    if shop.company() == 1 and ok:  # XUPING: кэшбэк по уровням (уровень в момент покупки) и обмены Plus
        import exchanges
        exchanges.init()
        ids = [r["id"] for r in ok]
        with core.db() as c:
            tat = {}
            for i in range(0, len(ids), 500):
                q = ids[i:i + 500]
                for x in c.execute(f"SELECT id, tier_at, COALESCE(exch_plus, 0) AS xp FROM shop_sales WHERE id IN ({','.join('?' * len(q))})", q):
                    tat[x["id"]] = (x["tier_at"], x["xp"])
            d0 = day_from or core.now().strftime("%Y-%m-%d")
            d1 = day_to or day_from or core.now().strftime("%Y-%m-%d")
            used = c.execute("SELECT COUNT(*) FROM shop_exch e JOIN shop_sales s ON s.id=e.sale_id WHERE s.exch_plus>=1 AND e.company_id=1 "
                             "AND e.day BETWEEN ? AND ?", (d0, d1)).fetchone()[0]
        names = {"plus": "💎 Plus", "gold": "🥇 Gold" if "plus" in config.CLIENT_TIERS else "💎 Plus", "silver": "🥈 Silver",
                 "bronza": "🥉 Bronza"}
        agg = {}
        for r in ok:
            k = names.get((tat.get(r["id"]) or (None,))[0] or "", "— без уровня (раньше)")
            a = agg.setdefault(k, [0, 0.0])
            a[0] += 1
            a[1] += r.get("loyalty_amount") or 0
        tiers = {"cash": sorted([[k, round(v[1], 2), v[0]] for k, v in agg.items()], key=lambda x: -x[1]),
                 "plus_given": sum(1 for r in ok if (tat.get(r["id"]) or (None, 0))[1] >= 1), "plus_used": used}
    rep = repayments(uid, day_from or core.now().strftime("%Y-%m-%d"), day_to or day_from or core.now().strftime("%Y-%m-%d"))
    return {"count": s["count"], "total": s["total"], "avg": s["avg"], "discount": s["discount"], "amount": s["amount"],
            "points_spent": s["points_spent"], "loyalty": s["loyalty"], "bonus": s["bonus"],
            "debt": s["debt_new"], "repaid": rep["total"], "gross": s["gross"], "sales_n": s["sales_n"],
            "clients": len({r["client_id"] for r in ok}), "units": sum(sum(i["qty"] for i in (r.get("items") or [])) for r in ok),
            "by_pay": sorted(s["by_pay"].items(), key=lambda x: -x[1]), "by_point": s["by_point"], "by_seller": s["by_seller"],
            "by_day": s["by_day"], "returns": s["tx"]["return"], "tiers": tiers}
