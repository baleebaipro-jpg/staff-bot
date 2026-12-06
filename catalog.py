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
