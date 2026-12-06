"""ERP: каталог товаров — копия товаров BILLZ у нас (этап 1: «всё из BILLZ к себе»).

Товаров очень много (сотни тысяч), поэтому они лежат в отдельном файле базы DATA_DIR/catalog.db —
основная база (и резервная копия /backup) не раздувается.

- Полная загрузка (`start_full`) — в фоне, постранично, можно прерывать: продолжится с той же страницы.
- Обновления (`sync_due` из цикла бота) — раз в час только изменённые товары (last_updated_date).
- Поиск (`search`) — по названию, артикулу и штрихкоду; для продажи — цена и остаток по точке.
"""
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import core
import erp

PAGE = 100
DB_PATH = os.path.join(core._DATA_DIR, "catalog.db")
_run = {"running": False}


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init() -> None:
    with db() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS products(id TEXT PRIMARY KEY, name TEXT, sku TEXT, barcode TEXT, category TEXT,
                brand TEXT, image TEXT, price REAL, prices TEXT, stock REAL, stocks TEXT, unit TEXT, supply REAL,
                updated TEXT, synced TEXT, find TEXT);
            CREATE INDEX IF NOT EXISTS products_sku ON products(sku);
            CREATE INDEX IF NOT EXISTS products_barcode ON products(barcode);
            CREATE INDEX IF NOT EXISTS products_stock ON products(stock);
            CREATE TABLE IF NOT EXISTS shops(idx INTEGER PRIMARY KEY, billz_id TEXT UNIQUE, name TEXT);
            -- наши правки товара (только в ERP, BILLZ не трогаем); после обновления из BILLZ накладываются снова
            CREATE TABLE IF NOT EXISTS edits(id TEXT PRIMARY KEY, data TEXT, at TEXT);
            CREATE TABLE IF NOT EXISTS plog(id INTEGER PRIMARY KEY, pid TEXT, kind TEXT, text TEXT, qty REAL, shop INTEGER,
                by_uid INTEGER, at TEXT);
            CREATE INDEX IF NOT EXISTS plog_pid ON plog(pid);
        """)
        if "find" not in {r[1] for r in c.execute("PRAGMA table_info(products)")}:
            c.execute("ALTER TABLE products ADD COLUMN find TEXT")


def status() -> dict:
    return core.flag_json("catalog_sync") or {}


def _status(**kw) -> dict:
    st = dict(status(), **kw)
    core.flag_json("catalog_sync", st)
    return st


def _shop_idx(c, cache: dict, sid: str, name: str) -> int:
    """Магазины BILLZ — короткими номерами (id магазина длинный, а товаров сотни тысяч)."""
    if sid not in cache:
        c.execute("INSERT OR IGNORE INTO shops(billz_id, name) VALUES(?, ?)", (sid, name or ""))
        cache[sid] = c.execute("SELECT idx FROM shops WHERE billz_id=?", (sid,)).fetchone()[0]
    return cache[sid]


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _save(batch: list, synced: str) -> int:
    rows = []
    with db() as c:
        cache = {r["billz_id"]: r["idx"] for r in c.execute("SELECT * FROM shops")}
        for p in batch:
            if not p.get("id"):
                continue
            prices = {}
            for sp in p.get("shop_prices") or []:
                if sp.get("shop_id"):
                    prices[_shop_idx(c, cache, sp["shop_id"], sp.get("shop_name"))] = _num(sp.get("promo_price") or sp.get("retail_price"))
            stocks = {}
            for sm in p.get("shop_measurement_values") or []:
                if sm.get("shop_id") and _num(sm.get("active_measurement_value")):
                    stocks[_shop_idx(c, cache, sm["shop_id"], sm.get("shop_name"))] = _num(sm.get("active_measurement_value"))
            vals = set(prices.values())
            main = max(vals) if vals else 0
            cats = p.get("categories") or []
            img = p.get("main_image_url") or ""
            if not img:
                for ph in p.get("photos") or []:
                    if ph.get("photo_url"):
                        img = ph["photo_url"]
                        break
            rows.append((p["id"], (p.get("name") or "").strip(), (p.get("sku") or "").strip(), str(p.get("barcode") or "").strip(),
                         (cats[0].get("name") if cats else "") or "", p.get("brand_name") or "", img, main,
                         json.dumps(prices, separators=(",", ":")) if len(vals) > 1 else "",
                         sum(stocks.values()), json.dumps(stocks, separators=(",", ":")) if stocks else "",
                         ((p.get("measurement_unit") or {}).get("short_name") or "шт"), _num(p.get("supply_price")),
                         str(p.get("updated_at") or "")[:19], synced,
                         # для поиска без учёта заглавных букв (SQLite сам так умеет только для латиницы)
                         " ".join(str(x or "") for x in (p.get("name"), p.get("sku"), p.get("barcode"))).lower()))
        c.executemany("INSERT OR REPLACE INTO products(id, name, sku, barcode, category, brand, image, price, prices, stock, "
                      "stocks, unit, supply, updated, synced, find) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        ids = [r[0] for r in rows]
        for i in range(0, len(ids), 500):  # наши правки — поверх свежих данных BILLZ
            part = ids[i:i + 500]
            for e in c.execute("SELECT id FROM edits WHERE id IN (%s)" % ",".join("?" * len(part)), part).fetchall():
                _apply_edit(c, e["id"])
    return len(rows)


def _pages(params: dict, start_page: int, on_page) -> None:
    page = start_page
    while page <= 20000:
        for attempt in range(4):
            try:
                res = erp._api("GET", "/v2/products", params=dict(params, page=page, limit=PAGE),
                               timeout=erp.SEARCH_TIMEOUT) or {}
                break
            except erp.BillzError as e:
                if e.code in (400, 403, 404) or attempt == 3:
                    raise
                time.sleep(5 * (attempt + 1))  # BILLZ занят / слишком часто — ждём и повторяем
        batch = res.get("products") or []
        on_page(page, batch, res.get("count"))
        if len(batch) < PAGE:
            return
        page += 1
        time.sleep(0.3)


def full_sync() -> dict:
    """Скачать весь каталог BILLZ (продолжает с прерванной страницы)."""
    st = status()
    resume = st.get("full_running_page") if st.get("full_started") else None
    started = st.get("full_started") if resume else core.now().strftime(core.FMT)
    # время начала по UTC — с него потом пойдут обновления изменённых товаров
    utc_mark = st.get("utc_mark") if resume else datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    _status(running=True, full_started=started, utc_mark=utc_mark, error=None, total=st.get("total") if resume else None)
    loaded = st.get("loaded", 0) if resume else 0

    def on_page(page, batch, count):
        nonlocal loaded
        loaded += _save(batch, started)
        _status(full_running_page=page + 1, loaded=loaded, total=int(count) if count is not None else status().get("total"))

    try:
        _pages({"include_empty_stocks": "true"}, resume or 1, on_page)
        with db() as c:  # удалённые в BILLZ — убираем (только после полной загрузки)
            c.execute("DELETE FROM products WHERE synced<?", (started,))
        return _status(running=False, full_started=None, full_running_page=None, full_done=core.now().strftime("%d.%m.%Y %H:%M"),
                       since=utc_mark, loaded=loaded)
    except erp.BillzError as e:
        logging.warning("Каталог BILLZ: загрузка прервана: %s", e)
        return _status(running=False, error=str(e)[:200])


def update_sync() -> dict:
    """Только товары, изменённые с прошлого раза (новые, цены, остатки)."""
    st = status()
    since = st.get("since")
    if not since:
        return st
    mark = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    # с запасом 10 минут: часы BILLZ и наши могут немного расходиться
    since = (datetime.strptime(since, "%Y-%m-%d %H:%M:%S") - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    n = {"v": 0}

    def on_page(page, batch, count):
        n["v"] += _save(batch, core.now().strftime(core.FMT))

    try:
        _pages({"include_empty_stocks": "true", "last_updated_date": since}, 1, on_page)
        return _status(since=mark, updated_at=core.now().strftime("%d.%m %H:%M"), updated_n=n["v"], error=None)
    except erp.BillzError as e:
        logging.warning("Каталог BILLZ: обновление не удалось: %s", e)
        return _status(error=str(e)[:200])


def _bg(fn) -> bool:
    if _run["running"] or not erp.enabled():
        return False
    _run["running"] = True

    def run():
        try:
            fn()
        except Exception:  # noqa: BLE001 — фоновая загрузка не должна ронять бота
            logging.exception("Каталог BILLZ")
            _status(running=False, error="внутренняя ошибка")
        finally:
            _run["running"] = False
    threading.Thread(target=run, daemon=True).start()
    return True


def start_full() -> bool:
    return _bg(full_sync)


def sync_due() -> None:
    """Из цикла бота: докачать прерванную полную загрузку (после перезапуска) или раз в час обновить изменённые."""
    if _run["running"] or not erp.enabled():
        return
    st = status()
    if st.get("full_started"):
        start_full()
    elif st.get("since") and time.time() - st.get("last_upd_ts", 0) > 3600:
        _status(last_upd_ts=time.time())
        _bg(update_sync)


# ---------- поиск и список ----------

def _billz_shop_of_point(point_id) -> int:
    """Наша точка продаж → номер магазина BILLZ в каталоге (по billz_id точки)."""
    if not point_id:
        return 0
    with core.db() as c:
        r = c.execute("SELECT billz_id FROM shop_points WHERE id=?", (int(point_id),)).fetchone()
    if not r or not r["billz_id"]:
        return 0
    with db() as c:
        s = c.execute("SELECT idx FROM shops WHERE billz_id=?", (r["billz_id"],)).fetchone()
    return s["idx"] if s else 0


def _item(r, shop: int) -> dict:
    prices = json.loads(r["prices"]) if r["prices"] else {}
    stocks = json.loads(r["stocks"]) if r["stocks"] else {}
    price = prices.get(str(shop), r["price"]) if shop else r["price"]
    stock = stocks.get(str(shop), 0) if shop else r["stock"]
    return {"id": r["id"], "name": r["name"], "sku": r["sku"], "barcode": r["barcode"], "category": r["category"],
            "image": r["image"], "price": price, "stock": stock, "stock_all": r["stock"], "unit": r["unit"] or "шт"}


def search(q: str = "", only: str = "all", offset: int = 0, limit: int = 30, point_id=None) -> dict:
    """only: all — все, stock — в наличии, empty — нет в наличии. Точное совпадение штрихкода / артикула — первым."""
    q = str(q or "").strip()
    shop = _billz_shop_of_point(point_id)
    where, args = [], []
    if only == "stock":
        where.append("stock > 0")
    elif only == "empty":
        where.append("stock <= 0")
    exact = []
    with db() as c:
        if q:
            exact = [dict(r) for r in c.execute("SELECT * FROM products WHERE barcode=? OR sku=? COLLATE NOCASE LIMIT 5", (q, q))]
            for w in q.lower().split()[:4]:
                where.append("instr(find, ?) > 0")
                args.append(w)
        sql = " WHERE " + " AND ".join(where) if where else ""
        rows = [dict(r) for r in c.execute(f"SELECT * FROM products{sql} ORDER BY stock > 0 DESC, updated DESC LIMIT ? OFFSET ?",
                                           args + [limit + 1, offset])]
        counts = {}
        if not q and not offset:
            counts = {"all": c.execute("SELECT COUNT(*) FROM products").fetchone()[0],
                      "stock": c.execute("SELECT COUNT(*) FROM products WHERE stock > 0").fetchone()[0]}
    seen, items = set(), []
    for r in exact + rows[:limit]:
        if r["id"] not in seen:
            seen.add(r["id"])
            items.append(_item(r, shop))
    return {"items": items, "more": len(rows) > limit, "counts": counts, "status": status(), "exact": bool(exact)}


def get(pid: str):
    with db() as c:
        r = c.execute("SELECT * FROM products WHERE id=?", (str(pid),)).fetchone()
    return _item(r, 0) if r else None


def detail(pid: str):
    """Товар для панели справа (кабинет на компьютере): цены и остатки по магазинам BILLZ."""
    with db() as c:
        r = c.execute("SELECT * FROM products WHERE id=?", (str(pid),)).fetchone()
        if not r:
            return None
        shops = {str(x["idx"]): x["name"] for x in c.execute("SELECT idx, name FROM shops")}
    it = _item(r, 0)
    prices = json.loads(r["prices"]) if r["prices"] else {}
    stocks = json.loads(r["stocks"]) if r["stocks"] else {}
    it["supply"] = r["supply"]
    it["brand"] = r["brand"] or ""
    it["shops"] = [{"name": shops.get(k, "Магазин " + k), "price": prices.get(k, r["price"]), "stock": stocks.get(k, 0)}
                   for k in sorted(set(prices) | set(stocks), key=lambda k: shops.get(k, k))]
    return it


# ---------- правка товара в ERP (владелец или право «Изменять товары»); BILLZ не меняется ----------
FX_FLAG = "erp_fx"  # курсы для цены прихода: {"USD": 12700, "CNY": 1750}
CURS = ("UZS", "USD", "CNY")


def fx() -> dict:
    d = core.flag_json(FX_FLAG) or {}
    return {"USD": float(d.get("USD") or 12700), "CNY": float(d.get("CNY") or 1750)}


def _edits(c, pid) -> dict:
    r = c.execute("SELECT data FROM edits WHERE id=?", (str(pid),)).fetchone()
    return json.loads(r["data"]) if r and r["data"] else {}


def _apply_edit(c, pid) -> None:
    """Правки из edits → в строку товара (поиск, продажа, ценники видят новые данные)."""
    r = c.execute("SELECT * FROM products WHERE id=?", (str(pid),)).fetchone()
    e = _edits(c, pid)
    if not r or not e:
        return
    d = dict(r)
    for k in ("name", "sku", "barcode", "unit", "category", "brand"):
        if k in e:
            d[k] = e[k]
    prices = json.loads(d["prices"]) if d["prices"] else {}
    stocks = json.loads(d["stocks"]) if d["stocks"] else {}
    prices.update(e.get("prices") or {})
    stocks.update(e.get("stocks") or {})
    stocks = {k: v for k, v in stocks.items() if v}
    if prices:
        d["price"] = max(prices.values())
    d["stock"] = sum(stocks.values())
    sup = [v for v in (e.get("supply") or {}).values() if v]
    if sup:
        d["supply"] = sup[0]
    d["find"] = " ".join(str(x or "") for x in (d["name"], d["sku"], d["barcode"])).lower()
    c.execute("UPDATE products SET name=?, sku=?, barcode=?, unit=?, category=?, brand=?, price=?, prices=?, stock=?, stocks=?, "
              "supply=?, find=? WHERE id=?", (d["name"], d["sku"], d["barcode"], d["unit"], d["category"], d["brand"], d["price"],
                                            json.dumps(prices, separators=(",", ":")) if prices else "", d["stock"],
                                            json.dumps(stocks, separators=(",", ":")) if stocks else "", d["supply"], d["find"], d["id"]))


def _log(c, pid, kind, text, uid, qty=None, shop=None):
    c.execute("INSERT INTO plog(pid, kind, text, qty, shop, by_uid, at) VALUES(?, ?, ?, ?, ?, ?, ?)",
              (str(pid), kind, text, qty, shop, uid, core.now().strftime(core.FMT)))


def _fmt(v) -> str:
    return f"{v:,.2f}".rstrip("0").rstrip(".").replace(",", " ")


def full(pid: str, with_supply: bool = True):
    """Товар целиком: для карточки справа и страницы «Редактирование товара»."""
    with db() as c:
        r = c.execute("SELECT * FROM products WHERE id=?", (str(pid),)).fetchone()
        if not r:
            return None
        shops = [dict(x) for x in c.execute("SELECT idx, name FROM shops ORDER BY name")]
        e = _edits(c, pid)
        logs = [dict(x) for x in c.execute("SELECT * FROM plog WHERE pid=? ORDER BY id DESC LIMIT 100", (str(pid),))]
    it = _item(r, 0)
    prices = json.loads(r["prices"]) if r["prices"] else {}
    stocks = json.loads(r["stocks"]) if r["stocks"] else {}
    it.update({"brand": r["brand"] or "", "desc": e.get("desc", ""), "cur": e.get("cur", "UZS"), "fx": fx(), "edited": bool(e),
               "shops": [{"idx": s["idx"], "name": s["name"] or f"Магазин {s['idx']}",
                          "price": prices.get(str(s["idx"]), r["price"]), "stock": stocks.get(str(s["idx"]), 0),
                          "supply": (e.get("supply") or {}).get(str(s["idx"]), r["supply"] or 0),
                          "whole": (e.get("whole") or {}).get(str(s["idx"]), 0), "low": (e.get("low") or {}).get(str(s["idx"]), 0)}
                         for s in shops]})
    if not with_supply:
        it.pop("supply", None)
        for s in it["shops"]:
            s.pop("supply", None)
    names = {s["idx"]: s["name"] for s in shops}
    hist = [{"at": x["at"], "kind": x["kind"], "text": x["text"], "qty": x["qty"], "shop": names.get(x["shop"], ""),
             "by": core.name(x["by_uid"]) if x["by_uid"] else ""} for x in logs]
    try:  # продажи этого товара в ERP
        with core.db() as c:
            for x in c.execute("SELECT i.qty, s.id, s.created_at, p.title FROM shop_sale_items i JOIN shop_sales s ON s.id=i.sale_id "
                               "LEFT JOIN shop_points p ON p.id=s.point_id WHERE i.product_id=? ORDER BY s.id DESC LIMIT 100", (str(pid),)):
                hist.append({"at": x["created_at"], "kind": "sale", "text": f"Продажа №{x['id']}", "qty": -(x["qty"] or 1),
                             "shop": x["title"] or "", "by": ""})
    except Exception:  # noqa: BLE001
        logging.exception("история товара")
    hist.sort(key=lambda h: h["at"] or "", reverse=True)
    for h in hist:
        a = h["at"] or ""
        h["date"] = f"{a[8:10]}.{a[5:7]}.{a[:4]} {a[11:19]}" if a else ""
    it["history"] = hist
    return it


def save(uid: int, pid: str, d: dict):
    """Сохранить правку товара. d: name, sku, barcode, unit, category, brand, desc, cur, fx,
    shops: [{idx, supply, price, whole, stock, low}]. Меняется только у нас."""
    name = str(d.get("name") or "").strip()[:200]
    sku = str(d.get("sku") or "").strip()[:64]
    barcode = str(d.get("barcode") or "").strip()[:64]
    if not name:
        return False, "Введите наименование."
    if not sku or not barcode:
        return False, "Артикул и штрихкод обязательны (можно «Сгенерировать»)."
    cur = d.get("cur") if d.get("cur") in CURS else "UZS"
    with db() as c:
        r = c.execute("SELECT * FROM products WHERE id=?", (str(pid),)).fetchone()
        if not r:
            return False, "Товар не найден."
        dup = c.execute("SELECT name FROM products WHERE barcode=? AND id<>?", (barcode, str(pid))).fetchone()
        if dup:
            return False, f"Такой штрихкод уже у товара «{dup['name']}»."
        dup = c.execute("SELECT name FROM products WHERE sku=? COLLATE NOCASE AND id<>?", (sku, str(pid))).fetchone()
        if dup:
            return False, f"Такой артикул уже у товара «{dup['name']}»."
        old = dict(r)
        e = _edits(c, pid)
        old_prices = json.loads(r["prices"]) if r["prices"] else {}
        old_stocks = json.loads(r["stocks"]) if r["stocks"] else {}
        shops = {str(x["idx"]): x["name"] for x in c.execute("SELECT idx, name FROM shops")}
        changes = []
        for k, t in (("name", "Наименование"), ("sku", "Артикул"), ("barcode", "Штрихкод")):
            v = {"name": name, "sku": sku, "barcode": barcode}[k]
            if (old[k] or "") != v:
                changes.append(f"{t}: {old[k] or '—'} → {v}")
            e[k] = v
        for k in ("unit", "category", "brand", "desc"):
            v = str(d.get(k) or "").strip()[:(2000 if k == "desc" else 80)]
            if k == "unit":
                v = v or "шт"
            e[k] = v
        e["cur"] = cur
        for key in ("supply", "prices", "whole", "stocks", "low"):
            e.setdefault(key, {})
        for sh in d.get("shops") or []:
            k = str(int(sh.get("idx") or 0))
            if k not in shops:
                continue
            try:
                vals = {f: max(0.0, float(str(sh.get(f) if sh.get(f) not in (None, "") else 0).replace(" ", "").replace(",", ".")))
                        for f in ("supply", "price", "whole", "stock", "low")}
            except (TypeError, ValueError):
                return False, f"Проверьте числа: {shops[k]}."
            op, os_ = old_prices.get(k, r["price"]) or 0, old_stocks.get(k, 0) or 0
            if abs(op - vals["price"]) > 0.005:
                changes.append(f"Цена ({shops[k]}): {_fmt(op)} → {_fmt(vals['price'])}")
            if abs(os_ - vals["stock"]) > 0.005:
                _log(c, pid, "stock", f"Остаток: {_fmt(os_)} → {_fmt(vals['stock'])}", uid, vals["stock"] - os_, int(k))
            e["supply"][k], e["prices"][k], e["whole"][k], e["stocks"][k], e["low"][k] = (
                vals["supply"], vals["price"], vals["whole"], vals["stock"], vals["low"])
        try:
            rates = {x: float(str((d.get("fx") or {}).get(x) or 0).replace(",", ".")) for x in ("USD", "CNY")}
            if any(v > 0 for v in rates.values()):
                core.flag_json(FX_FLAG, dict(fx(), **{x: v for x, v in rates.items() if v > 0}))
        except (TypeError, ValueError):
            pass
        c.execute("INSERT OR REPLACE INTO edits(id, data, at) VALUES(?, ?, ?)",
                  (str(pid), json.dumps(e, ensure_ascii=False), core.now().strftime(core.FMT)))
        _apply_edit(c, pid)
        _log(c, pid, "edit", "Изменён" + (": " + "; ".join(changes) if changes else ""), uid)
    return True, "✅ Товар сохранён"


def add_stock(uid: int, pid: str, shop_idx, qty):
    try:
        k, q = str(int(shop_idx)), float(str(qty).replace(",", "."))
    except (TypeError, ValueError):
        return False, "Выберите магазин и количество."
    if not q:
        return False, "Введите количество."
    with db() as c:
        r = c.execute("SELECT * FROM products WHERE id=?", (str(pid),)).fetchone()
        sh = c.execute("SELECT name FROM shops WHERE idx=?", (int(k),)).fetchone()
        if not r or not sh:
            return False, "Товар или магазин не найден."
        cur = (json.loads(r["stocks"]) if r["stocks"] else {}).get(k, 0) or 0
        if cur + q < 0:
            return False, f"В магазине только {_fmt(cur)}."
        e = _edits(c, pid)
        e.setdefault("stocks", {})[k] = cur + q
        c.execute("INSERT OR REPLACE INTO edits(id, data, at) VALUES(?, ?, ?)",
                  (str(pid), json.dumps(e, ensure_ascii=False), core.now().strftime(core.FMT)))
        _apply_edit(c, pid)
        _log(c, pid, "add", ("Добавлены остатки" if q > 0 else "Убраны остатки"), uid, q, int(k))
    return True, f"✅ Остаток в «{sh['name']}»: {_fmt(cur + q)}"
