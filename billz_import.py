"""Перенос из BILLZ в RADI ERP (компания XUPING) — «так же, как в BILLZ».

1) Скачать (в фоне, можно повторять — докачивает): клиенты (/v1/client), чеки (/v1/transaction-report-table),
   товары в чеках (/v1/customer-purchases-table), карточки клиентов с заметками (/v1/customer/{id}), долги (/v1/debt).
   Всё лежит «как есть» в таблицах bx_* — в ERP ничего не меняется.
2) Разложить по ERP (кнопка владельца, повторный запуск добавляет только новое):
   - магазины BILLZ ↔ филиалы ERP (по номеру в названии: «XUPING Jewelry 87» = «87 Urikzor», можно поменять вручную);
     чеки магазинов без филиала не переносятся;
   - клиенты по номеру телефона: найден — дополнить (имя, дата рождения, пол, второй номер, BILLZ id), нет — создать;
   - заметки BILLZ → заметка клиента; баланс бонусов → баллы клиента (одна строка «Перенос из BILLZ», без сообщений);
   - чеки → продажи ERP (shop_sales.billz_order): филиал, продавец (sellers.employee_of; нет в RADI TEAM — имя текстом),
     оплаты (типы оплат по названию, нет — создаются), товары, возвраты и обмены; без баллов, KPI и сообщений;
   - непогашенные долги → долг по своему чеку (или отдельной строкой), напоминания по ним выключены (флаг billz_debt_remind).
3) «Отменить перенос» — убрать всё перенесённое (продажи, баллы, созданных клиентов).
"""
import json
import logging
import re
import threading
import time
from datetime import date, timedelta

import config
import core
import erp
import shop

START = date(2019, 1, 1)  # «за всё время»: раньше этой даты в BILLZ у нас продаж нет
_run = {"on": False}


def init() -> None:
    with core.db() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS bx_clients(id TEXT PRIMARY KEY, data TEXT);
            CREATE TABLE IF NOT EXISTS bx_orders(id TEXT PRIMARY KEY, day TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS bx_items(id INTEGER PRIMARY KEY, order_id TEXT, day TEXT, data TEXT);
            CREATE INDEX IF NOT EXISTS bx_items_order ON bx_items(order_id);
            CREATE INDEX IF NOT EXISTS bx_items_day ON bx_items(day);
            CREATE TABLE IF NOT EXISTS bx_cards(id TEXT PRIMARY KEY, data TEXT, at TEXT);
            CREATE TABLE IF NOT EXISTS bx_debts(id TEXT PRIMARY KEY, data TEXT);
            CREATE TABLE IF NOT EXISTS bx_shops(id TEXT PRIMARY KEY, name TEXT);
        """)
        for tbl, col, ddl in (("shop_sales", "billz_order", "TEXT"), ("shop_sales", "seller_name", "TEXT"),
                              ("shop_clients", "billz_id", "TEXT"), ("shop_clients", "billz_new", "INTEGER DEFAULT 0")):
            if col not in {r[1] for r in c.execute(f"PRAGMA table_info({tbl})")}:
                c.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS shop_sales_billz ON shop_sales(billz_order) WHERE billz_order IS NOT NULL")
        c.execute("CREATE TABLE IF NOT EXISTS shop_debt_pays(id INTEGER PRIMARY KEY, sale_id INTEGER, client_id INTEGER, "
                  "amount REAL, pay_type_id INTEGER, by_uid INTEGER, note TEXT, created_at TEXT)")
        if "billz_tx" not in {r[1] for r in c.execute("PRAGMA table_info(shop_debt_pays)")}:  # погашение из истории BILLZ
            c.execute("ALTER TABLE shop_debt_pays ADD COLUMN billz_tx TEXT")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS shop_debt_pays_bx ON shop_debt_pays(billz_tx) WHERE billz_tx IS NOT NULL")
        c.execute("CREATE INDEX IF NOT EXISTS shop_clients_billz ON shop_clients(billz_id)")


def status() -> dict:
    st = core.flag_json("billz_import") or {}
    with core.db() as c:
        st["have"] = {k: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                      for k, t in (("clients", "bx_clients"), ("orders", "bx_orders"), ("items", "bx_items"),
                                   ("cards", "bx_cards"), ("debts", "bx_debts"))}
        st["done"] = {"sales": c.execute("SELECT COUNT(*) FROM shop_sales WHERE billz_order IS NOT NULL").fetchone()[0],
                      "clients": c.execute("SELECT COUNT(*) FROM shop_clients WHERE billz_id IS NOT NULL").fetchone()[0],
                      "new_clients": c.execute("SELECT COUNT(*) FROM shop_clients WHERE billz_new=1").fetchone()[0]}
    st["running"] = _run["on"]
    st["hist_running"] = _hist["on"]
    # скачивание не дошло до конца (сервер перезапускался — например, после обновления): карточек / долгов нет
    st["incomplete"] = not _run["on"] and st["have"]["clients"] > 0 and (
        st.get("dl_done") is False or (st.get("dl_done") is None and st["have"]["cards"] == 0))
    return st


def _st(**kw) -> None:
    st = core.flag_json("billz_import") or {}
    st.update(kw)
    core.flag_json("billz_import", st)


def _pages(path: str, params: dict, key: str, on_batch, limit: int = 100) -> int:
    """Постранично: BILLZ режет размер страницы — при 400 уменьшаем."""
    page, n = 1, 0
    while page <= 5000:
        try:
            res = erp._api("GET", path, params=dict(params, page=page, limit=limit), timeout=erp.SEARCH_TIMEOUT) or {}
        except erp.BillzError as e:
            if e.code == 400 and limit > 10 and "shop" not in str(e).lower():
                limit = 50 if limit > 50 else 20 if limit > 20 else 10
                continue
            raise
        batch = res.get(key) or []
        if batch:
            on_batch(batch)
        n += len(batch)
        if len(batch) < limit:
            break
        page += 1
        time.sleep(0.15)
    return n


def _months(start: date, end: date):
    d = start
    while d <= end:
        nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        yield d, min(end, nxt - timedelta(days=1))
        d = nxt


# ---------- 1) скачать ----------

def _dl_shops() -> None:
    res = erp._api("GET", "/v1/shop", params={"page": 1, "limit": 100}) or {}
    with core.db() as c:
        for s in res.get("shops") or []:
            if s.get("id"):
                c.execute("INSERT OR REPLACE INTO bx_shops(id, name) VALUES(?, ?)", (s["id"], s.get("name") or ""))


def _dl_clients() -> None:
    def save(batch):
        with core.db() as c:
            c.executemany("INSERT OR REPLACE INTO bx_clients(id, data) VALUES(?, ?)",
                          [(x["id"], json.dumps(x, ensure_ascii=False)) for x in batch if x.get("id")])
        _st(step="Клиенты", loaded=status()["have"]["clients"])
    _pages("/v1/client", {}, "clients", save)


def _dl_sales(full: bool) -> None:
    """Чеки и товары по месяцам. Повторно — только последние 2 месяца (старые уже скачаны)."""
    end = core.now().date()
    done = (core.flag_json("billz_import") or {}).get("sales_upto")
    start = START if full or not done else date.fromisoformat(done) - timedelta(days=62)
    shops = ",".join(erp.shop_ids())
    for a, b in _months(max(start, START), end):
        fa, fb = a.isoformat(), b.isoformat()
        _st(step=f"Чеки и товары: {a:%m.%Y}")

        def orders(batch):
            with core.db() as c:
                for x in batch:  # заметка продажи изменилась в BILLZ — обновить и в перенесённой продаже ERP
                    oid = x.get("order_id") or x.get("row_id")
                    o = c.execute("SELECT data FROM bx_orders WHERE id=?", (oid,)).fetchone() if oid else None
                    if o:
                        try:
                            erp.sync_sale_note(c, oid, json.loads(o[0] or "{}").get("comment"), x.get("comment"))
                        except ValueError:
                            pass
                c.executemany("INSERT OR REPLACE INTO bx_orders(id, day, data) VALUES(?, ?, ?)",
                              [(x.get("order_id") or x.get("row_id"), str(x.get("date") or "")[:10], json.dumps(x, ensure_ascii=False))
                               for x in batch if x.get("order_id") or x.get("row_id")])
        _pages("/v1/transaction-report-table", {"start_date": fa, "end_date": fb, "shop_ids": shops}, "rows", orders)
        with core.db() as c:
            c.execute("DELETE FROM bx_items WHERE day BETWEEN ? AND ?", (fa, fb))

        def items(batch):
            with core.db() as c:
                c.executemany("INSERT INTO bx_items(order_id, day, data) VALUES(?, ?, ?)",
                              [(x.get("order_id"), str(x.get("created_at") or "")[:10] or fa, json.dumps(x, ensure_ascii=False))
                               for x in batch if x.get("order_id")])
        try:
            _pages("/v1/customer-purchases-table", {"start_date": fa, "end_date": fb, "shop_ids": shops, "with_customers": "false"},
                   "purchases", items)
        except erp.BillzError as e:  # без товаров чеки всё равно переносятся
            logging.warning("BILLZ перенос: товары %s: %s", fa, e)
            _st(items_error=str(e)[:200])
        _st(sales_upto=fb)


def _dl_cards() -> None:
    """Карточки клиентов (заметки, долг, пол…) — по одному клиенту, докачиваются после перерыва."""
    with core.db() as c:
        ids = [r[0] for r in c.execute("SELECT id FROM bx_clients WHERE id NOT IN (SELECT id FROM bx_cards)")]
        since = (core.now() - timedelta(days=62)).strftime("%Y-%m-%d")
        recent = set()  # у кого были покупки за 2 месяца — карточку скачать заново (могли появиться заметки)
        for (data,) in c.execute("SELECT data FROM bx_orders WHERE day>=?", (since,)):
            try:
                cu = json.loads(data or "{}").get("customer_id")
            except ValueError:
                continue
            if cu:
                recent.add(cu)
        have = set(ids)
        ids += [i for i in recent if i not in have]
    total = len(ids)
    for i, cid in enumerate(ids):
        try:
            d = erp._api("GET", f"/v1/customer/{cid}") or {}
        except erp.BillzError as e:
            if e.code in (404, 400):
                d = {}
            else:
                raise
        with core.db() as c:
            c.execute("INSERT OR REPLACE INTO bx_cards(id, data, at) VALUES(?, ?, ?)",
                      (cid, json.dumps(d, ensure_ascii=False), core.now().strftime(core.FMT)))
        if i % 50 == 0:
            _st(step=f"Карточки и заметки: {i} из {total}")
        time.sleep(0.12)
    n = cards_notes_sync()  # новые заметки из BILLZ — сразу в карточки клиентов ERP (без повторного «Перенести»)
    if n:
        _st(notes_added=n)


def _dl_debts() -> None:
    def save(batch):
        with core.db() as c:
            c.executemany("INSERT OR REPLACE INTO bx_debts(id, data) VALUES(?, ?)",
                          [(x["id"], json.dumps(x, ensure_ascii=False)) for x in batch if x.get("id")])
    _pages("/v1/debt", {"shop_ids": ",".join(erp.shop_ids())}, "data", save)


def start_download(full: bool = False) -> tuple:
    if not erp.enabled():
        return False, "BILLZ не подключён (нет ключа в Railway)."
    if _run["on"]:
        return False, "Уже идёт — подождите."
    _run["on"] = True

    def run():
        try:
            _st(error=None, started=core.now().strftime("%d.%m %H:%M"), step="Магазины", dl_done=False)
            _dl_shops()
            _st(step="Клиенты")
            _dl_clients()
            _dl_sales(full)
            _st(step="Долги")
            _dl_debts()
            _dl_cards()
            _st(step="✅ Скачано", downloaded=core.now().strftime("%d.%m.%Y %H:%M"), dl_done=True)
        except Exception as e:  # noqa: BLE001
            logging.exception("BILLZ перенос: скачивание")
            _st(error=str(e)[:300], step="⚠️ Остановилось — нажмите «Скачать» ещё раз, продолжит с места остановки")
        finally:
            _run["on"] = False
    threading.Thread(target=run, daemon=True).start()
    return True, "📥 Скачивание из BILLZ запущено — идёт в фоне (может занять пару часов). Можно закрыть страницу."


# ---------- магазины ↔ филиалы ----------

def _num(s) -> str:
    m = re.findall(r"\d+", str(s or ""))
    return m[0] if m else ""


def shops_map(cid: int) -> list:
    """Магазины BILLZ и филиалы компании: [{id, name, orders, point_id}]. Пустые связи — подобрать по номеру."""
    with core.db() as c:
        shops = {r["id"]: r["name"] for r in c.execute("SELECT * FROM bx_shops")}
        cnt = {}
        for r in c.execute("SELECT data FROM bx_orders"):
            d = json.loads(r[0])
            sid = d.get("shop_id")
            cnt[sid] = cnt.get(sid, 0) + 1
            shops.setdefault(sid, d.get("shop_name") or "")
        pts = [dict(r) for r in c.execute("SELECT id, title, billz_id FROM shop_points WHERE company_id=?", (cid,))]
        for sid, name in shops.items():
            if any(p["billz_id"] == sid for p in pts) or not _num(name):
                continue
            hit = [p for p in pts if not p["billz_id"] and _num(p["title"]) == _num(name)]
            if len(hit) == 1:
                c.execute("UPDATE shop_points SET billz_id=? WHERE id=?", (sid, hit[0]["id"]))
                hit[0]["billz_id"] = sid
    return [{"id": sid, "name": name, "orders": cnt.get(sid, 0),
             "point_id": next((p["id"] for p in pts if p["billz_id"] == sid), None)} for sid, name in sorted(shops.items(), key=lambda x: x[1] or "")]


def set_shop(cid: int, shop_id: str, point_id) -> tuple:
    with core.db() as c:
        c.execute("UPDATE shop_points SET billz_id=NULL WHERE company_id=? AND billz_id=?", (cid, shop_id))
        if point_id:
            c.execute("UPDATE shop_points SET billz_id=? WHERE id=? AND company_id=?", (shop_id, int(point_id), cid))
    return True, "🔗 Сохранено"


# ---------- 2) разложить по ERP ----------

def _pay_type(c, name: str, cache: dict) -> int:
    """Тип оплаты ERP по названию из BILLZ (без учёта регистра — в Python: lower() SQLite не знает кириллицу); нет — создать."""
    if not cache:
        for r in c.execute("SELECT id, title, kind FROM shop_pay_types ORDER BY sort, id"):
            cache.setdefault((r["title"] or "").strip().lower(), r["id"])
            cache.setdefault("kind:" + (r["kind"] or ""), r["id"])
    key = (name or "Наличные").strip().lower()
    if key not in cache:
        kind = "nasiya" if re.search(shop.NASIYA_RE, key) else "debt" if re.search(r"долг|qarz|debt|nasiya", key) else "normal"
        if kind == "debt" and "kind:debt" in cache:  # «Долг» в BILLZ = «В долг» в ERP
            cache[key] = cache["kind:debt"]
        else:
            cache[key] = c.execute("INSERT INTO shop_pay_types(title, icon, kind, sort) VALUES(?, ?, ?, 50)",
                                   ((name or "Наличные").strip()[:40], "💳", kind)).lastrowid
    return cache[key]


def _gender(g) -> str:
    g = str(g or "").lower()
    return "f" if g.startswith("f") or g.startswith("ж") else "m" if g.startswith("m") else ""


def _card_notes(c, sid: int, card: dict) -> int:
    """Заметки из карточки клиента BILLZ → «Заметки» клиента ERP (только недостающие, без повторов)."""
    added, now = 0, core.now().strftime(core.FMT)
    for n in (card.get("notes") or []):
        txt = str(n.get("value") or "").strip()[:1000]
        if txt and not c.execute("SELECT 1 FROM shop_client_notes WHERE client_id=? AND text=?", (sid, txt)).fetchone():
            at = str(n.get("created_at") or "")[:19].replace("T", " ")
            c.execute("INSERT INTO shop_client_notes(client_id, text, by_name, src, created_at, company_id) VALUES(?, ?, 'BILLZ', 'billz', ?, ?)",
                      (sid, txt, at or now, shop.billz_company() or 1))
            added += 1
    return added


def _erp_client_of(c, bid: str, card: dict):
    """Клиент ERP для клиента BILLZ: по billz_id, иначе по номеру."""
    row = c.execute("SELECT id FROM shop_clients WHERE billz_id=?", (bid,)).fetchone()
    if row:
        return row[0]
    for p in (card.get("phone_numbers") or []):
        t = shop._tail(p)
        if len(t) >= 9:
            row = c.execute("SELECT id FROM shop_clients WHERE phone LIKE ? OR phone2 LIKE ?", ("%" + t, "%" + t)).fetchone()
            if row:
                return row[0]
    return None


def cards_notes_sync(ids=None) -> int:
    """Скачанные карточки BILLZ (bx_cards) → заметки клиентов ERP. ids — только эти клиенты BILLZ."""
    added = 0
    with core.db() as c:
        if ids is not None:
            ids = [i for i in ids if i]
            if not ids:
                return 0
            rows = c.execute(f"SELECT id, data FROM bx_cards WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
        else:
            rows = c.execute("SELECT id, data FROM bx_cards").fetchall()
        for bid, data in rows:
            try:
                card = json.loads(data or "{}")
            except ValueError:
                continue
            if not card.get("notes"):
                continue
            sid = _erp_client_of(c, bid, card)
            if sid:
                added += _card_notes(c, sid, card)
    return added


_card_at = {}


def refresh_cards(ids, limit: int = 15) -> int:
    """Свежие карточки BILLZ (заметки клиента) для клиентов с новыми продажами / заметками.
    Только чтение из BILLZ; одного клиента — не чаще раза в 30 минут."""
    now = time.time()
    todo = [i for i in dict.fromkeys(ids) if i and now - _card_at.get(i, 0) > 1800][:limit]
    if not todo:
        return 0
    init()
    got = []
    for bid in todo:
        _card_at[bid] = now
        try:
            d = erp._api("GET", f"/v1/customer/{bid}") or {}
        except erp.BillzError:
            continue
        with core.db() as c:
            c.execute("INSERT OR REPLACE INTO bx_cards(id, data, at) VALUES(?, ?, ?)",
                      (bid, json.dumps(d, ensure_ascii=False), core.now().strftime(core.FMT)))
        got.append(bid)
        time.sleep(0.12)
    return cards_notes_sync(got)


def _clients(c, cid: int) -> dict:
    """bx_clients → shop_clients. Возвращает {billz_id: id клиента ERP}."""
    cards = {r[0]: json.loads(r[1] or "{}") for r in c.execute("SELECT id, data FROM bx_cards")}
    out = {}
    now = core.now().strftime(core.FMT)
    for r in c.execute("SELECT id, data FROM bx_clients").fetchall():
        x = json.loads(r[1])
        card = cards.get(r[0]) or {}
        phones = [shop._phone(p) for p in (x.get("phone_numbers") or card.get("phone_numbers") or []) if len(shop._tail(p)) >= 9]
        name = " ".join(s for s in ((x.get("first_name") or "").strip(), (x.get("last_name") or "").strip()) if s)
        birth = erp._date(x.get("date_of_birth") or x.get("birth_date") or card.get("date_of_birth")) or ""
        gender = _gender(x.get("gender") or card.get("gender"))
        notes = [f"BILLZ {str(n.get('created_at') or '')[:10]}: {n.get('value')}" for n in (card.get("notes") or []) if n.get("value")]
        row = c.execute("SELECT * FROM shop_clients WHERE billz_id=?", (r[0],)).fetchone()
        for p in phones:
            if row:
                break
            t = "%" + shop._tail(p)
            row = c.execute("SELECT * FROM shop_clients WHERE phone LIKE ? OR phone2 LIKE ?", (t, t)).fetchone()
        if not row and not phones:
            continue  # без номера клиента в ERP не завести (продажи останутся без клиента)
        if row:
            sid = row["id"]
            c.execute("UPDATE shop_clients SET billz_id=?, name=COALESCE(NULLIF(name, ''), ?), birth=COALESCE(NULLIF(birth, ''), ?), "
                      "gender=COALESCE(NULLIF(gender, ''), ?) WHERE id=?", (r[0], name or None, birth or None, gender or None, sid))
            if len(phones) > 1 and not row["phone2"] and shop._tail(phones[1]) != shop._tail(row["phone"]):
                busy = c.execute("SELECT 1 FROM shop_clients WHERE phone LIKE ? OR phone2 LIKE ?",
                                 ("%" + shop._tail(phones[1]),) * 2).fetchone()
                if not busy:
                    c.execute("UPDATE shop_clients SET phone2=? WHERE id=?", (phones[1], sid))
            old = row["note"] or ""
        else:
            p2 = phones[1] if len(phones) > 1 and shop._tail(phones[1]) != shop._tail(phones[0]) else None
            if p2 and c.execute("SELECT 1 FROM shop_clients WHERE phone LIKE ? OR phone2 LIKE ?", ("%" + shop._tail(p2),) * 2).fetchone():
                p2 = None
            if c.execute("SELECT 1 FROM shop_clients WHERE phone2 LIKE ?", ("%" + shop._tail(phones[0]),)).fetchone():
                continue
            sid = c.execute("INSERT INTO shop_clients(phone, name, birth, gender, phone2, billz_id, billz_new, created_at) "
                            "VALUES(?, ?, ?, ?, ?, ?, 1, ?)", (phones[0], name or None, birth or None, gender or None, p2, r[0],
                                                                str(x.get("created_at") or "")[:19].replace("T", " ") or now)).lastrowid
            old = ""
        shop.add_member(c, sid, shop.billz_company() or 1)  # клиент BILLZ — клиент компании, к которой подключён BILLZ
        _card_notes(c, sid, card)  # заметки BILLZ — во вкладку «Заметки» клиента (с датой)
        add = [n for n in notes if n not in old]
        if add:
            c.execute("UPDATE shop_clients SET note=? WHERE id=?", (("\n".join(([old] if old else []) + add))[:4000], sid))
        bal = float(x.get("balance") if x.get("balance") is not None else card.get("balance") or 0)
        # баллы в ERP = баланс BILLZ: то, что уже начислено в ERP (продажи из чата), не удваиваем.
        # Только ERP — не вычитаем (остаются после переноса): 'to_frozen' (бонус ушёл в замороженный — в BILLZ он в балансе),
        # 'dum' (хвост — BILLZ его не начисляет). 'billz_bonus' вычитается: это то, что начислил BILLZ (sale3.py).
        bco = shop.billz_company() or 1  # баллы BILLZ — баллы этой компании
        bal -= float(c.execute("SELECT COALESCE(SUM(amount), 0) FROM shop_loyalty WHERE client_id=? AND kind NOT IN ('import', 'to_frozen', 'dum') "
                               "AND COALESCE(company_id, 1)=?", (sid, bco)).fetchone()[0])
        imp = c.execute("SELECT id FROM shop_loyalty WHERE client_id=? AND kind='import'", (sid,)).fetchone()
        if imp:
            c.execute("UPDATE shop_loyalty SET amount=? WHERE id=?", (bal, imp["id"]))
        elif abs(bal) >= 1:
            c.execute("INSERT INTO shop_loyalty(client_id, amount, kind, note, created_at, company_id) VALUES(?, ?, 'import', ?, ?, ?)",
                      (sid, bal, "Перенос из BILLZ", now, bco))
        out[r[0]] = sid
        if len(out) % 300 == 0:  # частями: база не занята надолго (касса, боты, кабинет пишут в неё же)
            c.commit()
    return out


def _sales(c, cid: int, cl: dict) -> dict:
    import sellers
    pts = {r["billz_id"]: r["id"] for r in c.execute("SELECT id, billz_id FROM shop_points WHERE company_id=? AND billz_id IS NOT NULL", (cid,))}
    have = {r[0] for r in c.execute("SELECT billz_order FROM shop_sales WHERE billz_order IS NOT NULL")}
    pays, seller_cache, n, skipped = {}, {}, 0, {}
    # продажи из чата уже есть в ERP (savdo_erp) и в BILLZ — тот же клиент, день и сумма: не дублировать
    erp_own = {(r[0], r[1], round(r[2] or 0)) for r in c.execute(
        "SELECT client_id, substr(created_at, 1, 10), amount - COALESCE(discount, 0) FROM shop_sales "
        "WHERE company_id=? AND billz_order IS NULL AND client_id IS NOT NULL", (cid,))}
    for r in c.execute("SELECT id, data FROM bx_orders ORDER BY day").fetchall():
        if r[0] in have:
            continue
        x = json.loads(r[1])
        pt = pts.get(x.get("shop_id"))
        if not pt:
            skipped[x.get("shop_name") or "?"] = skipped.get(x.get("shop_name") or "?", 0) + 1
            continue
        typ = erp._otype(x)
        names = erp._seller_names(x)
        sname = names[0] if names else ""
        if sname not in seller_cache:
            seller_cache[sname] = sellers.employee_of(sname) if sname else None
        total, gross = float(x.get("total_price") or 0), float(x.get("gross_sales") or 0)
        amount, disc = (gross, gross - total) if typ == "SALE" and gross > total else (abs(total), 0)
        status = "ok" if typ == "SALE" else "return" if typ == "RETURN" else "exchange"
        at = str(x.get("date") or "")[:19].replace("T", " ")
        if typ == "SALE" and (cl.get(x.get("customer_id")), at[:10], round(total)) in erp_own:
            continue
        note = ("BILLZ №" + str(x.get("external_id") or x.get("order_number") or "")).strip() + (" · " + x["comment"] if x.get("comment") else "")
        sid = c.execute(
            "INSERT INTO shop_sales(point_id, cashier_id, seller_id, client_id, amount, points_spent, revenue, loyalty_on, loyalty_pct, "
            "loyalty_amount, bonus_amount, exchange, debt_amount, kpi_mode, status, note, created_at, discount, company_id, billz_order, seller_name) "
            "VALUES(?, NULL, ?, ?, ?, 0, ?, 0, 0, 0, 0, ?, 0, 'billz', ?, ?, ?, ?, ?, ?, ?)",
            (pt, seller_cache[sname], cl.get(x.get("customer_id")), amount, total, 1 if typ == "EXCHANGE" else 0, status, note[:300],
             at, disc, cid, r[0], ", ".join(names)[:120] or None)).lastrowid
        for p in x.get("payments") or []:
            s = float(p.get("sum") or 0)
            if abs(s) >= 0.5:
                c.execute("INSERT INTO shop_sale_pay(sale_id, pay_type_id, amount) VALUES(?, ?, ?)",
                          (sid, _pay_type(c, p.get("payment_type_name"), pays), s))
        for it in c.execute("SELECT data FROM bx_items WHERE order_id=?", (r[0],)).fetchall():
            y = json.loads(it[0])
            q = float(y.get("sold_measurement_value") or 0) - float(y.get("returned_measurement_value") or 0) or float(y.get("sold_measurement_value") or 0)
            g = float(y.get("gross_sales") or 0)
            c.execute("INSERT INTO shop_sale_items(sale_id, product_id, name, sku, barcode, price, qty) VALUES(?, ?, ?, ?, ?, ?, ?)",
                      (sid, y.get("product_id"), y.get("product_name") or y.get("product_base_name") or "", y.get("product_sku") or "",
                       y.get("product_barcode") or "", round(g / q, 2) if q else g, q or 1))
        n += 1
        if n % 300 == 0:  # частями: сначала сохранить, потом писать ход (иначе перенос ждёт сам себя — «database is locked»)
            c.commit()
            _st(step=f"Раскладываю чеки: {n}")
    return {"sales": n, "skipped": skipped}


def _debts(c, cid: int, cl: dict) -> int:
    n = 0
    due_def = (core.now() + timedelta(days=30)).strftime("%Y-%m-%d")
    pts = [r["id"] for r in c.execute("SELECT id FROM shop_points WHERE company_id=? AND billz_id IS NOT NULL ORDER BY id", (cid,))]
    for r in c.execute("SELECT id, data FROM bx_debts").fetchall():
        d = json.loads(r[1])
        if d.get("deleted_at") or d.get("status") == "fully_paid":
            continue
        left = float(d.get("amount") or 0) - float(d.get("paid_amount") or 0)
        if left < 0.5:
            continue
        due = erp._date(d.get("repayment_at_tz") or d.get("repayment_date")) or due_def
        sale = c.execute("SELECT id, debt_amount FROM shop_sales WHERE billz_order=?", (d.get("order_id") or "-",)).fetchone()
        if sale:
            if not sale["debt_amount"]:
                c.execute("UPDATE shop_sales SET debt_amount=?, debt_due=? WHERE id=?", (left, due, sale["id"]))
                n += 1
            continue
        key = "debt:" + r[0]
        if c.execute("SELECT 1 FROM shop_sales WHERE billz_order=?", (key,)).fetchone():
            continue
        client = cl.get((d.get("customer") or {}).get("id") or d.get("customer_id"))
        c.execute("INSERT INTO shop_sales(point_id, client_id, amount, revenue, loyalty_on, debt_amount, debt_due, kpi_mode, status, note, "
                  "created_at, discount, company_id, billz_order) VALUES(?, ?, ?, 0, 0, ?, ?, 'billz', 'ok', ?, ?, 0, ?, ?)",
                  (pts[0] if pts else None, client, left, left, due, f"Долг из BILLZ (заказ №{d.get('order_number') or '—'})",
                   str(d.get("created_at") or "")[:19].replace("T", " ") or core.now().strftime(core.FMT), cid, key))
        n += 1
    return n


def apply(uid: int) -> tuple:
    if shop.staff_row(uid).get("role") != "owner":
        return False, "Переносит только владелец."
    if _run["on"]:
        return False, "Идёт скачивание или перенос — подождите."
    import savdo_erp
    cid = savdo_erp.company_id()
    shops_map(cid)
    _run["on"] = True
    _st(step="Раскладываю…", error=None, result=None)
    threading.Thread(target=_apply_run, args=(cid,), daemon=True).start()
    return True, "⏳ Раскладываю по ERP — идёт в фоне, обновите страницу через пару минут."


def _apply_run(cid: int) -> None:
    try:
        _st(step="Раскладываю клиентов…", error=None)
        with core.db() as c:
            cl = _clients(c, cid)
        _st(step="Раскладываю чеки…")
        with core.db() as c:
            s = _sales(c, cid, cl)
        _st(step="Раскладываю долги…")
        with core.db() as c:
            dn = _debts(c, cid, cl)
        _st(step="✅ Разложено", applied=core.now().strftime("%d.%m.%Y %H:%M"), skipped=s["skipped"])
        sk = ", ".join(f"{k} — {v}" for k, v in s["skipped"].items())
        _st(result=(f"✅ Перенесено: клиентов {len(cl)}, чеков {s['sales']}, долгов {dn}."
                    + (f"\nНе перенесены (магазин без филиала): {sk}" if sk else "")))
    except Exception as e:  # noqa: BLE001
        logging.exception("BILLZ перенос: разложить")
        _st(error=str(e)[:300], step="⚠️ Ошибка при раскладке")
    finally:
        _run["on"] = False


def undo(uid: int) -> tuple:
    if shop.staff_row(uid).get("role") != "owner":
        return False, "Отменяет только владелец."
    with core.db() as c:
        ids = [r[0] for r in c.execute("SELECT id FROM shop_sales WHERE billz_order IS NOT NULL")]
        for i in range(0, len(ids), 500):
            part = ",".join(map(str, ids[i:i + 500]))
            for t in ("shop_sale_pay", "shop_sale_items", "shop_debt_pays"):
                c.execute(f"DELETE FROM {t} WHERE sale_id IN ({part})")
        c.execute("DELETE FROM shop_sales WHERE billz_order IS NOT NULL")
        c.execute("DELETE FROM shop_loyalty WHERE kind='import'")
        c.execute("DELETE FROM shop_client_notes WHERE src='billz'")
        c.execute("DELETE FROM shop_clients WHERE billz_new=1 AND id NOT IN (SELECT client_id FROM shop_sales WHERE client_id IS NOT NULL)")
        c.execute("UPDATE shop_clients SET billz_id=NULL, billz_new=0")
    _st(step="Перенос отменён", applied=None, result=None)
    return True, f"↩️ Перенос отменён: убрано продаж {len(ids)}"


# ---------- погашения долгов из BILLZ → RADI ERP (раз в 30 мин, только чтение BILLZ) ----------
# Долг перенесён из BILLZ (shop_sales.billz_order = заказ BILLZ или «debt:<id>»). В BILLZ его погасили (paid_amount вырос /
# fully_paid) — в ERP записывается «Погашение из BILLZ» на разницу: остаток ERP опускается до остатка BILLZ.
# Если в ERP уже погасили сами (остаток ERP ≤ остатка BILLZ) — ничего не пишем: двойного погашения нет.
_dsync = {"t": 0.0, "on": False, "last": None}
DEBT_SYNC_EVERY = 1800


def debt_sync_tick() -> None:
    """Из фоновых проверок (shop.daily): не чаще раза в 30 минут, в отдельном потоке."""
    if _dsync["on"] or time.time() - _dsync["t"] < DEBT_SYNC_EVERY:
        return
    try:
        if not erp.enabled():
            return
    except Exception:  # noqa: BLE001
        return
    _dsync.update(t=time.time(), on=True)

    def run():
        try:
            _dsync["last"] = sync_debt_pays()
        except Exception:  # noqa: BLE001
            logging.exception("ERP: погашения долгов из BILLZ")
        finally:
            _dsync["on"] = False
    threading.Thread(target=run, daemon=True).start()


def sync_debt_pays(debts: list = None) -> dict:
    """debts — список долгов BILLZ (/v1/debt); без него — скачать. Возвращает {"n": записано, "sum": сумма}."""
    if debts is None:
        debts = []
        _pages("/v1/debt", {"shop_ids": ",".join(erp.shop_ids()), "with_transactions": "true"}, "data", debts.extend)
    n, total, now, pays = 0, 0.0, core.now().strftime(core.FMT), {}
    with core.db() as c:
        paid = {r[0]: r[1] or 0 for r in c.execute("SELECT sale_id, SUM(amount) FROM shop_debt_pays GROUP BY sale_id")}
        have = {r[0] for r in c.execute("SELECT billz_tx FROM shop_debt_pays WHERE billz_tx IS NOT NULL")}
        for d in debts:
            if not isinstance(d, dict) or d.get("deleted_at"):
                continue
            keys = [k for k in (d.get("order_id"), "debt:" + str(d.get("id") or "")) if k and k != "debt:"]
            sale = None
            for k in keys:
                sale = c.execute("SELECT id, client_id, debt_amount FROM shop_sales WHERE billz_order=? AND status='ok' "
                                 "AND debt_amount>0", (k,)).fetchone()
                if sale:
                    break
            if not sale:
                continue
            b_left = 0.0 if d.get("status") == "fully_paid" else max(0.0, float(d.get("amount") or 0) - float(d.get("paid_amount") or 0))
            e_left = round((sale["debt_amount"] or 0) - (paid.get(sale["id"]) or 0), 2)
            part = round(e_left - b_left, 2)
            if part < 0.5:
                continue
            # сначала — сами погашения BILLZ (дата, магазин, способ оплаты), которых ещё нет; остаток ERP не ниже остатка BILLZ
            put = 0.0
            for row in _tx_rows(c, d, pays):
                if row["tx"] in have or row["amount"] > part - put + 0.5:
                    continue
                _put_pay(c, sale, row)
                have.add(row["tx"])
                put += row["amount"]
            rest = round(part - put, 2)
            if rest >= 0.5:  # истории нет (или не вся) — одной строкой на разницу, как раньше
                c.execute("INSERT INTO shop_debt_pays(sale_id, client_id, amount, pay_type_id, by_uid, note, created_at) "
                          "VALUES(?, ?, ?, NULL, NULL, ?, ?)", (sale["id"], sale["client_id"], rest,
                                                                 f"Погашение из BILLZ (заказ №{d.get('order_number') or '—'})", now))
            if part >= e_left - 0.5:
                c.execute("UPDATE shop_sales SET kpi_mode='now' WHERE id=? AND kpi_mode='pending'", (sale["id"],))
            paid[sale["id"]] = (paid.get(sale["id"]) or 0) + part
            n += 1
            total += part
    if n:
        logging.info("ERP: погашений из BILLZ записано %s на %s", n, total)
    return {"n": n, "sum": round(total, 2)}


# ---------- полная история долгов из BILLZ (кнопка владельца, повторно — без дублей) ----------
# Раньше переносился только остаток долга. Теперь: у продажи — полная сумма долга BILLZ, каждое погашение — своей строкой
# (дата, магазин, способ оплаты; shop_debt_pays.billz_tx), прежние строки «Погашение из BILLZ» на разницу убираются.
# Остаток долга в ERP не меняется (погашения, сделанные в самой R-Kassa, остаются). Полностью погашенные долги — тоже,
# если их продажа есть в ERP. В BILLZ ничего не пишется.

def _local(v) -> str:
    """Дата BILLZ → «ГГГГ-ММ-ДД ЧЧ:ММ:СС» по Ташкенту (с поясом — перевести, без пояса — как есть)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    s = str(v or "").strip()
    if not s:
        return ""
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        return s[:19].replace("T", " ")
    if t.tzinfo:
        t = t.astimezone(ZoneInfo(config.TIMEZONE)).replace(tzinfo=None)
    return t.strftime(core.FMT)


def _tx_rows(c, d: dict, pays: dict) -> list:
    """Погашения долга BILLZ (with_transactions=true) → строки: [{tx, amount, at, pay_type_id, note}], старые — первыми."""
    out = []
    for t in d.get("transactions") or []:
        if not isinstance(t, dict) or not t.get("id"):
            continue
        at = _local(t.get("created_at_tz") or t.get("created_at"))
        sh = t.get("shop") if isinstance(t.get("shop"), dict) else {}
        note = "Погашение в BILLZ" + (" · " + sh["name"] if sh.get("name") else "") + (" · " + str(t["comment"]) if t.get("comment") else "")
        parts = [p for p in (t.get("payments") or []) if isinstance(p, dict) and abs(float(p.get("amount") or 0)) >= 0.5]
        if not parts:
            parts = [{"amount": t.get("amount"), "payment_type": None}]
        for i, p in enumerate(parts):
            a = round(float(p.get("amount") or 0), 2)
            if a < 0.5:
                continue
            pt = p.get("payment_type")
            name = (pt.get("name") if isinstance(pt, dict) else pt) or p.get("payment_type_name") or ""
            out.append({"tx": f"{t['id']}:{i}", "amount": a, "at": at, "note": note[:200],
                        "pay_type_id": _pay_type(c, name, pays) if name else None})
    return sorted(out, key=lambda x: x["at"])


def _put_pay(c, sale, row) -> None:
    c.execute("INSERT INTO shop_debt_pays(sale_id, client_id, amount, pay_type_id, by_uid, note, created_at, billz_tx) "
              "VALUES(?, ?, ?, ?, NULL, ?, ?, ?)", (sale["id"], sale["client_id"], row["amount"], row["pay_type_id"],
                                                   row["note"], row["at"] or core.now().strftime(core.FMT), row["tx"]))


_hist = {"on": False}


def debt_history(uid: int) -> tuple:
    if shop.staff_row(uid).get("role") != "owner":
        return False, "Только владелец."
    if not erp.enabled():
        return False, "BILLZ не подключён (нет ключа в Railway)."
    if _run["on"] or _hist["on"]:
        return False, "Уже идёт — подождите."
    _hist["on"] = True
    _st(hist_step="⏳ Скачиваю долги из BILLZ…", hist_error=None)

    def run():
        try:
            debts = []
            _pages("/v1/debt", {"shop_ids": ",".join(erp.shop_ids()), "with_transactions": "true"}, "data", debts.extend)
            with core.db() as c:
                c.executemany("INSERT OR REPLACE INTO bx_debts(id, data) VALUES(?, ?)",
                              [(x["id"], json.dumps(x, ensure_ascii=False)) for x in debts if isinstance(x, dict) and x.get("id")])
            _st(hist_step=f"⏳ Раскладываю историю: долгов {len(debts)}…")
            r = apply_history(debts)
            _st(hist_step="✅ История долгов перенесена", hist_at=core.now().strftime("%d.%m.%Y %H:%M"),
                hist_result=(f"Долгов: {r['debts']} (из них погашенных {r['closed']}), погашений: {r['pays']} на "
                             f"{r['sum']:,.0f} UZS".replace(",", " ")
                             + (f"\nНет продажи в ERP (не перенесены): {r['nosale']}" if r["nosale"] else "")))
        except Exception as e:  # noqa: BLE001
            logging.exception("BILLZ: история долгов")
            _st(hist_error=str(e)[:300], hist_step="⚠️ Остановилось — нажмите ещё раз")
        finally:
            _hist["on"] = False
    threading.Thread(target=run, daemon=True).start()
    return True, "⏳ Переношу историю долгов из BILLZ — в фоне, пара минут."


def apply_history(debts: list) -> dict:
    res = {"debts": 0, "closed": 0, "pays": 0, "sum": 0.0, "nosale": 0}
    pays = {}
    with core.db() as c:
        for d in debts:
            if not isinstance(d, dict) or d.get("deleted_at") or not d.get("id"):
                continue
            sale = None
            for k in (d.get("order_id"), "debt:" + str(d["id"])):
                if k:
                    sale = c.execute("SELECT * FROM shop_sales WHERE billz_order=? AND status='ok'", (k,)).fetchone()
                    if sale:
                        break
            A = round(float(d.get("amount") or 0), 2)
            b_left = 0.0 if d.get("status") == "fully_paid" else max(0.0, round(A - float(d.get("paid_amount") or 0), 2))
            if not sale:
                res["nosale"] += 1
                continue
            rows = _tx_rows(c, d, pays)
            if A < 0.5 or not rows:
                continue
            old = [dict(x) for x in c.execute("SELECT * FROM shop_debt_pays WHERE sale_id=?", (sale["id"],))]
            had = sale["debt_amount"] or 0
            left_now = round(max(0.0, had - sum(x["amount"] or 0 for x in old)), 2) if had > 0 else b_left
            agg = [x["id"] for x in old if not x.get("billz_tx") and str(x.get("note") or "").startswith("Погашение из BILLZ")]
            own = sum(x["amount"] or 0 for x in old if not x.get("billz_tx") and x["id"] not in agg)
            have = {x["billz_tx"] for x in old if x.get("billz_tx")}
            for i in agg:
                c.execute("DELETE FROM shop_debt_pays WHERE id=?", (i,))
            for row in rows:
                if row["tx"] in have or c.execute("SELECT 1 FROM shop_debt_pays WHERE billz_tx=?", (row["tx"],)).fetchone():
                    continue
                _put_pay(c, sale, row)
                res["pays"] += 1
                res["sum"] += row["amount"]
            bx_paid = c.execute("SELECT COALESCE(SUM(amount), 0) FROM shop_debt_pays WHERE sale_id=? AND billz_tx IS NOT NULL",
                                (sale["id"],)).fetchone()[0]
            total = round(left_now + bx_paid + own, 2)  # остаток не меняется
            if str(sale["billz_order"] or "").startswith("debt:"):  # отдельная строка «Долг из BILLZ»: сумма = долг (в продажи не идёт)
                c.execute("UPDATE shop_sales SET debt_amount=?, amount=? WHERE id=?", (total, total, sale["id"]))
            else:
                c.execute("UPDATE shop_sales SET debt_amount=? WHERE id=?", (total, sale["id"]))
            if not sale["debt_due"]:
                due = erp._date(d.get("repayment_at_tz") or d.get("repayment_date"))
                if due:
                    c.execute("UPDATE shop_sales SET debt_due=? WHERE id=?", (due, sale["id"]))
            res["debts"] += 1
            res["closed"] += 1 if left_now < 0.5 else 0
    res["sum"] = round(res["sum"], 2)
    return res
