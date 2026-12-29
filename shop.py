"""ERP XUPING — свой учёт продаж, баллов и бонусов (этап 1).

Точки продаж, роли и права сотрудников, типы оплаты, настройки лояльности,
ввод продажи кассиром, баллы лояльности (1 балл = 1 сум) и бонусы
(рассрочка — Uzum Nasiya, Variant, Iman, Anor Bank: заморожены на 210 дней, потом сами переходят в баллы).

Клиент ERP — по номеру телефона (shop_clients), связан с клиентом бота (clients.user_id),
если тот зарегистрирован с этим номером. Баланс баллов — сумма проводок shop_loyalty.
"""
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta

import config
import core
import i18n

ROLES = {"owner": "Владелец", "senior": "Старший", "cashier": "Кассир", "seller": "Продавец"}
PERMS = {
    "sell": "Вводить продажи",
    "return": "Возвраты",
    "unfreeze": "Размораживать бонусы",
    "settings": "Настройки ERP",
    "delete": "Удалять продажи",
    "debts": "Принимать погашение долгов",
    "products": "Изменять товары",
    "bonus_edit": "Менять бонусы клиентов",
    "backdate": "Пробивать продажи задним числом",
    "points": "Оплата баллами",
    "invest": "💰 Инвестиции (заявки, выплаты, настройки)",  # RADI Invest: руководитель бота — всегда; остальным — галочкой вручную
    "catalog": "📚 Каталог товаров (раздел в меню)",  # по умолчанию скрыт у всех; руководитель бота видит всегда
}
ROLE_PERMS = {"owner": set(PERMS) - {"invest", "catalog"}, "cashier": {"sell", "debts"}, "senior": set(), "seller": set()}
PAY_KINDS = {"normal": "Обычная", "debt": "В долг", "nasiya": "❄︎ Рассрочка — замороженный бонус (Uzum Nasiya, Variant, Iman, Anor Bank)"}
FREEZE_DAYS = 210  # замороженный бонус за рассрочку: 7 месяцев, потом сам переходит в баллы клиента
NASIYA_RE = r"nasiya|насия|насийя|рассроч|imanum|iman|иман|muddatli|installment|variant|вариант|anor|анор|uzum(?!\s*(bank|card|karta|pay))|узум"
DEFAULT_SETTINGS = {
    "loyalty_pct": 2.0,          # % баллов лояльности по умолчанию
    "plus_pct": 30.0,            # XUPING: кэшбэк уровня Plus (бывший Gold) в баллы; личный % клиента — главнее
    "loyalty_expire_days": 0,    # сгорание баллов после N дней без покупок (0 — не сгорают)
    "spend_limit_pct": 100.0,    # сколько % покупки можно оплатить баллами
    "client_live": False,        # ERP — основной для клиентов: уведомления и баллы в кабинете (выкл. на тестовый месяц)
}
DEFAULT_PAY_TYPES = [("Наличные", "💵", "normal"), ("Uzcard", "💳", "normal"), ("Humo", "💳", "normal"),
                     ("Click", "📱", "normal"), ("Payme", "📱", "normal"), ("Перевод", "🔁", "normal"),
                     ("Uzum Nasiya", "🟣", "nasiya"), ("В долг", "📝", "debt")]


def init() -> None:
    with core.db() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS shop_points(id INTEGER PRIMARY KEY, title TEXT, address TEXT, active INTEGER DEFAULT 1);
            CREATE TABLE IF NOT EXISTS shop_staff(user_id INTEGER PRIMARY KEY, role TEXT, point_id INTEGER, kpi_pct REAL DEFAULT 0,
                senior_id INTEGER, senior_pct REAL DEFAULT 0, perms TEXT DEFAULT '[]');
            CREATE TABLE IF NOT EXISTS shop_pay_types(id INTEGER PRIMARY KEY, title TEXT, icon TEXT, kind TEXT DEFAULT 'normal',
                active INTEGER DEFAULT 1, sort INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS shop_clients(id INTEGER PRIMARY KEY, phone TEXT UNIQUE, name TEXT, bot_uid INTEGER,
                note TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS shop_sales(id INTEGER PRIMARY KEY, point_id INTEGER, cashier_id INTEGER, seller_id INTEGER,
                client_id INTEGER, amount REAL, points_spent REAL DEFAULT 0, revenue REAL, loyalty_on INTEGER, loyalty_pct REAL,
                loyalty_amount REAL DEFAULT 0, bonus_amount REAL DEFAULT 0, bonus_frozen INTEGER DEFAULT 0,
                exchange INTEGER DEFAULT 0, debt_amount REAL DEFAULT 0, kpi_mode TEXT DEFAULT 'now', status TEXT DEFAULT 'ok',
                note TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS shop_sale_pay(sale_id INTEGER, pay_type_id INTEGER, amount REAL);
            CREATE TABLE IF NOT EXISTS shop_loyalty(id INTEGER PRIMARY KEY, client_id INTEGER, amount REAL, kind TEXT,
                sale_id INTEGER, note TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS shop_bonus(id INTEGER PRIMARY KEY, client_id INTEGER, sale_id INTEGER, amount REAL,
                unfreeze_at TEXT, status TEXT DEFAULT 'frozen', released_at TEXT, released_by INTEGER, reminded INTEGER DEFAULT 0);
        """)
        c.execute("CREATE TABLE IF NOT EXISTS shop_promos(id INTEGER PRIMARY KEY, code TEXT UNIQUE COLLATE NOCASE, mode TEXT, "
                  "value REAL, max_uses INTEGER DEFAULT 0, uses INTEGER DEFAULT 0, until TEXT, active INTEGER DEFAULT 1, created_at TEXT)")
        for tbl, col, ddl in (("shop_sales", "discount", "REAL DEFAULT 0"), ("shop_sales", "promo", "TEXT"),
                              ("shop_sales", "rtoken", "TEXT"), ("shop_points", "billz_id", "TEXT"),
                              ("shop_pay_types", "billz_id", "TEXT"), ("shop_clients", "birth", "TEXT"),
                              ("shop_clients", "gender", "TEXT"), ("shop_clients", "phone2", "TEXT"),
                              ("shop_sales", "contract", "TEXT"), ("shop_clients", "manager_id", "INTEGER"),
                              ("shop_clients", "tier", "TEXT"), ("shop_clients", "tier_at", "TEXT"),
                              ("shop_clients", "tier_sync", "INTEGER DEFAULT 1"),
                              ("shop_clients", "loyalty_pct", "REAL"),     # свой % баллов клиента (пусто — как в настройках)
                              ("shop_clients", "hidden", "INTEGER DEFAULT 0"),  # «удалён» владельцем, но есть продажи
                              ("shop_loyalty", "by_uid", "INTEGER"),
                              ("shop_bonus", "contract", "TEXT")):         # замороженный бонус — по номеру договора
            if col not in {r[1] for r in c.execute(f"PRAGMA table_info({tbl})")}:
                c.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")
        c.execute("CREATE TABLE IF NOT EXISTS shop_sale_items(sale_id INTEGER, product_id TEXT, name TEXT, sku TEXT, "
                  "barcode TEXT, price REAL, qty REAL)")
        c.execute("CREATE TABLE IF NOT EXISTS shop_logins(user_id INTEGER PRIMARY KEY, login TEXT UNIQUE COLLATE NOCASE, "
                  "salt TEXT, hash TEXT, fails INTEGER DEFAULT 0, locked_until TEXT, set_at TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS shop_offline_sales(lid TEXT PRIMARY KEY, sale_id INTEGER, user_id INTEGER, "
                  "created_at TEXT)")  # R-Kassa офлайн: продажа с устройства — один раз (повтор отправки не задвоит)
        c.execute("CREATE TABLE IF NOT EXISTS shop_drafts(id INTEGER PRIMARY KEY, cashier_id INTEGER, data TEXT, title TEXT, "
                  "created_at TEXT)")
        if not c.execute("SELECT 1 FROM shop_pay_types").fetchone():
            for i, (t, ic, k) in enumerate(DEFAULT_PAY_TYPES):
                c.execute("INSERT INTO shop_pay_types(title, icon, kind, sort) VALUES(?, ?, ?, ?)", (t, ic, k, i))
        # компании (RADI, XUPING …): у каждой свои филиалы (точки), сотрудники с доступами и продажи
        c.execute("CREATE TABLE IF NOT EXISTS shop_companies(id INTEGER PRIMARY KEY, title TEXT, active INTEGER DEFAULT 1, "
                  "sort INTEGER DEFAULT 0)")
        if not c.execute("SELECT 1 FROM shop_companies").fetchone():  # всё, что было до компаний, — XUPING
            c.execute("INSERT INTO shop_companies(id, title, sort) VALUES(1, 'XUPING', 2)")
            c.execute("INSERT INTO shop_companies(id, title, sort) VALUES(2, 'RADI', 1)")
        for tbl in ("shop_points", "shop_sales", "shop_drafts"):
            if "company_id" not in {r[1] for r in c.execute(f"PRAGMA table_info({tbl})")}:
                c.execute(f"ALTER TABLE {tbl} ADD COLUMN company_id INTEGER DEFAULT 1")
        c.execute("CREATE TABLE IF NOT EXISTS shop_access(user_id INTEGER, company_id INTEGER, role TEXT, point_id INTEGER, "
                  "kpi_pct REAL DEFAULT 0, senior_id INTEGER, senior_pct REAL DEFAULT 0, perms TEXT DEFAULT '[]', "
                  "PRIMARY KEY(user_id, company_id))")
        if not c.execute("SELECT 1 FROM shop_access").fetchone():  # прежние доступы — в XUPING
            c.execute("INSERT OR IGNORE INTO shop_access(user_id, company_id, role, point_id, kpi_pct, senior_id, senior_pct, perms) "
                      "SELECT user_id, 1, role, point_id, kpi_pct, senior_id, senior_pct, perms FROM shop_staff")
        for co in c.execute("SELECT id, title FROM shop_companies").fetchall():  # у каждой компании — хотя бы один филиал
            if not c.execute("SELECT 1 FROM shop_points WHERE company_id=?", (co["id"],)).fetchone():
                c.execute("INSERT INTO shop_points(title, address, company_id) VALUES('Основной магазин', '', ?)", (co["id"],))
    import catalog  # каталог товаров (копия BILLZ) — в отдельном файле базы
    catalog.init()
    import erp_clients  # долги и погашения
    erp_clients.init()
    import billz_import
    billz_import.init()
    import erp_slides  # слайдер рекламы в кабинете клиента
    erp_slides.init()
    import exchanges  # обмены по договору (QR в пятницу) и «Бонус получен»
    exchanges.init()
    import agreements  # доп. соглашение к договору рассрочки (согласие клиента в кабинете)
    agreements.init()
    _split_companies()


# ---------- клиенты по компаниям ----------
# У каждой компании свой мир клиентов (решение владельца): список клиентов, баллы, замороженные бонусы, заметки, долги,
# свой % и «скрыт» — отдельно. Один человек (номер телефона) — одна строка shop_clients (имя, номер, дата рождения общие),
# а «есть ли он в компании» — shop_client_co. Баллы / бонусы / заметки — с company_id (см. docs/ERP.md, «Компании отдельно»).

def _split_companies() -> None:
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS shop_client_co(client_id INTEGER, company_id INTEGER, hidden INTEGER DEFAULT 0, "
                  "loyalty_pct REAL, created_at TEXT, PRIMARY KEY(client_id, company_id))")
        c.execute("CREATE INDEX IF NOT EXISTS shop_client_co_co ON shop_client_co(company_id)")
        c.execute("CREATE TABLE IF NOT EXISTS shop_bonus_log(id INTEGER PRIMARY KEY, client_id INTEGER, kind TEXT, text TEXT, "
                  "amount REAL, by_uid INTEGER, created_at TEXT)")
        for tbl in ("shop_loyalty", "shop_bonus", "shop_client_notes", "shop_bonus_log"):
            if "company_id" not in {r[1] for r in c.execute(f"PRAGMA table_info({tbl})")}:
                c.execute(f"ALTER TABLE {tbl} ADD COLUMN company_id INTEGER")
        # проводка / бонус по продаже — компания продажи (где бы ни записали); продажа клиенту — клиент есть в этой компании
        for tbl in ("shop_loyalty", "shop_bonus"):
            c.execute(f"CREATE TRIGGER IF NOT EXISTS {tbl}_co AFTER INSERT ON {tbl} WHEN NEW.company_id IS NULL AND NEW.sale_id IS NOT NULL "
                      f"BEGIN UPDATE {tbl} SET company_id=(SELECT company_id FROM shop_sales WHERE id=NEW.sale_id) WHERE id=NEW.id; END")
        c.execute("CREATE TRIGGER IF NOT EXISTS shop_sales_cl_co AFTER INSERT ON shop_sales WHEN NEW.client_id IS NOT NULL "
                  "BEGIN INSERT OR IGNORE INTO shop_client_co(client_id, company_id, created_at) "
                  "VALUES(NEW.client_id, COALESCE(NEW.company_id, 1), NEW.created_at); "
                  "UPDATE shop_client_co SET hidden=0 WHERE client_id=NEW.client_id AND company_id=COALESCE(NEW.company_id, 1); END")
        c.execute("CREATE TRIGGER IF NOT EXISTS shop_sales_cl_co_u AFTER UPDATE OF client_id ON shop_sales WHEN NEW.client_id IS NOT NULL "
                  "BEGIN INSERT OR IGNORE INTO shop_client_co(client_id, company_id, created_at) "
                  "VALUES(NEW.client_id, COALESCE(NEW.company_id, 1), NEW.created_at); END")
    if not core.flag_once("clients_by_company_v1"):
        return
    bx = billz_company() or 1
    with core.db() as c:
        for tbl in ("shop_loyalty", "shop_bonus"):
            c.execute(f"UPDATE {tbl} SET company_id=(SELECT company_id FROM shop_sales s WHERE s.id={tbl}.sale_id) "
                      f"WHERE company_id IS NULL AND sale_id IS NOT NULL")
        cos = {}
        for cid, co in c.execute("SELECT DISTINCT client_id, COALESCE(company_id, 1) FROM shop_sales WHERE client_id IS NOT NULL"):
            cos.setdefault(cid, set()).add(co)
        only = {k: next(iter(v)) for k, v in cos.items() if len(v) == 1}  # покупал только в одной компании — всё его туда
        for tbl, bx_kinds in (("shop_loyalty", "kind='import'"), ("shop_bonus", "0"), ("shop_client_notes", "src IN ('billz', 'old')"),
                              ("shop_bonus_log", "0")):
            for r in c.execute(f"SELECT id, client_id, {bx_kinds} AS bx FROM {tbl} WHERE company_id IS NULL").fetchall():
                c.execute(f"UPDATE {tbl} SET company_id=? WHERE id=?", (bx if r["bx"] else only.get(r["client_id"], 1), r["id"]))
        now = core.now().strftime(core.FMT)
        c.execute("INSERT OR IGNORE INTO shop_client_co(client_id, company_id, created_at) "
                  "SELECT client_id, COALESCE(company_id, 1), MIN(created_at) FROM shop_sales WHERE client_id IS NOT NULL GROUP BY 1, 2")
        for tbl in ("shop_loyalty", "shop_bonus", "shop_client_notes"):
            c.execute(f"INSERT OR IGNORE INTO shop_client_co(client_id, company_id, created_at) "
                      f"SELECT DISTINCT client_id, company_id, ? FROM {tbl} WHERE client_id IS NOT NULL AND company_id IS NOT NULL", (now,))
        c.execute("INSERT OR IGNORE INTO shop_client_co(client_id, company_id, created_at) "
                  "SELECT id, ?, created_at FROM shop_clients WHERE billz_id IS NOT NULL AND billz_id<>''", (bx,))
        c.execute("INSERT OR IGNORE INTO shop_client_co(client_id, company_id, created_at) "  # без покупок — как было, в XUPING
                  "SELECT id, 1, created_at FROM shop_clients WHERE id NOT IN (SELECT client_id FROM shop_client_co)")
        c.execute("UPDATE shop_client_co SET hidden=1 WHERE client_id IN (SELECT id FROM shop_clients WHERE hidden=1)")
        c.execute("UPDATE shop_client_co SET loyalty_pct=(SELECT loyalty_pct FROM shop_clients WHERE id=shop_client_co.client_id)")


def co_of(co=None) -> int:
    return int(co or company())


def member(c, cid, co=None) -> dict:
    """Строка клиента в компании (hidden, loyalty_pct) или None — клиента в этой компании нет."""
    r = c.execute("SELECT * FROM shop_client_co WHERE client_id=? AND company_id=?", (int(cid), co_of(co))).fetchone()
    return dict(r) if r else None


def add_member(c, cid, co=None) -> None:
    c.execute("INSERT OR IGNORE INTO shop_client_co(client_id, company_id, created_at) VALUES(?, ?, ?)",
              (int(cid), co_of(co), core.now().strftime(core.FMT)))
    c.execute("UPDATE shop_client_co SET hidden=0 WHERE client_id=? AND company_id=?", (int(cid), co_of(co)))


def member_ids(c, co=None, with_hidden=False) -> set:
    return {r[0] for r in c.execute("SELECT client_id FROM shop_client_co WHERE company_id=?" + ("" if with_hidden else " AND hidden=0"),
                                    (co_of(co),))}


def balances(c, co=None) -> dict:
    """Баллы всех клиентов компании: {client_id: баланс}."""
    return {r[0]: r[1] for r in c.execute("SELECT client_id, SUM(amount) FROM shop_loyalty WHERE COALESCE(company_id, 1)=? "
                                          "GROUP BY client_id", (co_of(co),))}


# ---------- настройки ----------

def settings() -> dict:
    return dict(DEFAULT_SETTINGS, **(core.flag_json("shop_settings") or {}))


def save_settings(data: dict):
    st = settings()
    try:
        for k in ("loyalty_pct", "spend_limit_pct"):
            if k in data:
                v = float(data[k])
                if not 0 <= v <= 100:
                    return False, "Процент — от 0 до 100."
                st[k] = v
        if "loyalty_expire_days" in data:
            v = int(data["loyalty_expire_days"] or 0)
            if not 0 <= v <= 3650:
                return False, "Сгорание — от 0 до 3650 дней."
            st["loyalty_expire_days"] = v
    except (TypeError, ValueError):
        return False, "Проверьте числа."
    if "plus_pct" in data:  # XUPING: кэшбэк уровня Plus
        try:
            v = float(str(data["plus_pct"] or 0).replace(" ", "").replace(",", "."))
        except ValueError:
            return False, "Проверьте % для Plus."
        if not 0 <= v <= 100:
            return False, "% для Plus — от 0 до 100."
        st["plus_pct"] = v
    if "silver_min" in data:  # XUPING: «Минимум покупок для Silver» (0 — выключено), erp_clients.silver_auto
        try:
            v = float(str(data["silver_min"] or 0).replace(" ", "").replace(",", "."))
        except ValueError:
            return False, "Проверьте сумму для Silver."
        if v < 0:
            return False, "Сумма для Silver — не меньше 0."
        st["silver_min"] = v
    if "nav_mode" in data:  # «🚀 Наворот режим в рассрочках» — для всех договоров (вручную у договора — главнее)
        st["nav_mode"] = bool(data["nav_mode"])
    if "client_live" in data:
        st["client_live"] = bool(data["client_live"])
    if "tag_layout" in data:  # шаблон этикетки (ценника) — один для всех
        L = data["tag_layout"]
        if L is None:
            st.pop("tag_layout", None)
        else:
            if not isinstance(L, dict) or not isinstance(L.get("rows"), list) or len(L["rows"]) > 10:
                return False, "Неверный шаблон этикетки."
            keys = {"n", "p", "s", "b", "d"}
            rows = []
            for r in L["rows"]:
                if not isinstance(r, dict) or r.get("k") not in keys:
                    return False, "Неверный шаблон этикетки."
                num = lambda v, lo, hi, d=0: min(hi, max(lo, float(v))) if isinstance(v, (int, float)) else d
                rows.append({"k": r["k"], "show": bool(r.get("show")), "al": r.get("al") if r.get("al") in ("l", "c", "r") else "c",
                             "size": num(r.get("size"), 40, 250, 100), "w": int(num(r.get("w"), 100, 900, 400)),
                             "it": bool(r.get("it")), "dy": num(r.get("dy"), -4, 4), "h": num(r.get("h"), 0, 90)})
            fit = L.get("fit") if L.get("fit") in ("space-between", "flex-start", "center", "space-evenly") else "space-between"
            st["tag_layout"] = {"fit": fit, "rows": rows}
    core.flag_json("shop_settings", st)
    return True, "Настройки сохранены"


# ---------- сотрудники, роли, права ----------

# ---------- компании ----------
# Текущая компания — на время одного запроса (кабинет присылает её в заголовке X-Co, см. webapp.bind_company).
# Без запроса (фоновые задачи) — компания 1 (XUPING).
_ctx = threading.local()


def billz_company() -> int:
    """К какой компании подключён BILLZ (выбирает владелец на странице компании; 0 — ни к какой). Сначала — XUPING (1)."""
    v = core.flag_json("billz_company")
    return int(v.get("id", 1)) if isinstance(v, dict) else 1


def set_billz_company(cid: int) -> None:
    core.flag_json("billz_company", {"id": int(cid or 0)})


@contextmanager
def company_ctx(cid):
    """Временно работать с другой компанией (страница компании у владельца)."""
    old = getattr(_ctx, "co", None)
    _ctx.co = int(cid)
    try:
        yield
    finally:
        _ctx.co = old


def set_company(req) -> None:
    """Начало запроса: какую компанию просит кабинет (ещё не проверено)."""
    try:
        _ctx.req = int(req or 0) or None
    except (TypeError, ValueError):
        _ctx.req = None
    _ctx.co = None


def company() -> int:
    return getattr(_ctx, "co", None) or getattr(_ctx, "req", None) or 1


def companies(uid=None) -> list:
    """Компании: все (uid не указан или владелец) или те, где у сотрудника есть доступ."""
    with core.db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM shop_companies WHERE active=1 ORDER BY sort, id")]
        if uid is None or core.is_admin(uid):
            return rows
        mine = {r[0] for r in c.execute("SELECT company_id FROM shop_access WHERE user_id=?", (uid,))}
    return [r for r in rows if r["id"] in mine]


def bind_company(uid) -> int:
    """Проверить запрошенную компанию: можно только ту, где у сотрудника есть доступ; иначе — первая доступная."""
    ids = [r["id"] for r in companies(uid)]
    req = getattr(_ctx, "req", None)
    _ctx.co = req if req in ids else (ids[0] if ids else 1)
    return _ctx.co


def save_company(cid, title, active=True):
    title = str(title or "").strip()[:60]
    if not title:
        return False, "Введите название компании."
    with core.db() as c:
        if cid:
            if not active and c.execute("SELECT COUNT(*) FROM shop_companies WHERE active=1 AND id<>?", (int(cid),)).fetchone()[0] == 0:
                return False, "Нужна хотя бы одна компания."
            c.execute("UPDATE shop_companies SET title=?, active=? WHERE id=?", (title, int(bool(active)), int(cid)))
        else:
            cid = c.execute("INSERT INTO shop_companies(title, sort) VALUES(?, (SELECT COALESCE(MAX(sort), 0) + 1 FROM shop_companies))",
                            (title,)).lastrowid
            c.execute("INSERT INTO shop_points(title, address, company_id) VALUES('Основной магазин', '', ?)", (cid,))
    return True, f"Компания «{title}» сохранена"


def staff_row(uid: int) -> dict:
    """Роль сотрудника в ERP в текущей компании. Руководитель бота — всегда владелец."""
    if core.is_admin(uid):
        return {"user_id": uid, "role": "owner", "point_id": None, "kpi_pct": 0, "senior_id": None, "senior_pct": 0,
                "perms": sorted(PERMS)}
    with core.db() as c:
        r = c.execute("SELECT * FROM shop_access WHERE user_id=? AND company_id=?", (uid, company())).fetchone()
    if not r:
        return {}
    d = dict(r)
    d["perms"] = sorted(set(json.loads(d["perms"] or "[]")) | ROLE_PERMS.get(d["role"], set()))
    return d


def can(uid: int, perm: str) -> bool:
    return perm in staff_row(uid).get("perms", [])


def has_access(uid: int) -> bool:
    """Есть ли доступ к ERP хотя бы в одной компании (вход в приложение)."""
    if core.is_admin(uid):
        return True
    with core.db() as c:
        return bool(c.execute("SELECT 1 FROM shop_access WHERE user_id=?", (uid,)).fetchone())


def set_staff(owner: int, uid: int, role: str, point_id, kpi_pct, senior_id, senior_pct, perms):
    if not core.employee(uid):
        return False, "Сотрудник не найден."
    if role == "none":
        co = company()
        with core.db() as c:
            c.execute("DELETE FROM shop_access WHERE user_id=? AND company_id=?", (uid, co))
            c.execute("UPDATE shop_access SET senior_id=NULL WHERE senior_id=? AND company_id=?", (uid, co))
            if c.execute("SELECT 1 FROM shop_access WHERE user_id=?", (uid,)).fetchone():  # в другой компании доступ остался
                return True, f"{core.name(uid)}: доступ к этой компании закрыт"
            c.execute("DELETE FROM shop_logins WHERE user_id=?", (uid,))
            c.execute("DELETE FROM app_sessions WHERE user_id=? AND platform LIKE 'erp%'", (uid,))
            import staff_text as st
            c.execute("INSERT INTO outbox(chat_id, text, markup, via) VALUES(?, ?, 'staff_kb', 'staff')",
                      (uid, st.s(core.staff_lang(uid), "shop_closed")))
        return True, f"{core.name(uid)}: доступ к ERP закрыт"
    if role not in ROLES or role == "owner":
        return False, "Неверная роль."
    try:
        kpi_pct, senior_pct = float(kpi_pct or 0), float(senior_pct or 0)
        point_id = int(point_id) if point_id else None
        senior_id = int(senior_id) if senior_id else None
        if point_id and point_id not in {p["id"] for p in points()}:
            return False, "Этот филиал — в другой компании."
    except (TypeError, ValueError):
        return False, "Проверьте числа."
    if not (0 <= kpi_pct <= 100 and 0 <= senior_pct <= 100):
        return False, "KPI — от 0 до 100%."
    if senior_id == uid:
        return False, "Сотрудник не может быть старшим сам себе."
    # нельзя сделать «петлю»: старший не может быть помощником своего помощника
    s = senior_id
    for _ in range(50):
        if not s:
            break
        if s == uid:
            return False, "Так получится круг: этот старший сам в команде сотрудника."
        s = (staff_row(s) or {}).get("senior_id")
    perms = sorted(p for p in (perms or []) if p in PERMS)
    if not core.is_admin(owner):  # право «💰 Инвестиции» выдаёт только руководитель бота — у остальных оставляем как было
        with core.db() as c0:
            r0 = c0.execute("SELECT perms FROM shop_access WHERE user_id=? AND company_id=?", (uid, company())).fetchone()
        had_inv = bool(r0) and "invest" in json.loads(r0["perms"] or "[]")
        perms = sorted((set(perms) - {"invest"}) | ({"invest"} if had_inv else set()))
    with core.db() as c:
        had = c.execute("SELECT role FROM shop_access WHERE user_id=?", (uid,)).fetchone()
        c.execute("INSERT OR REPLACE INTO shop_access(user_id, company_id, role, point_id, kpi_pct, senior_id, senior_pct, perms) "
                  "VALUES(?, ?, ?, ?, ?, ?, ?, ?)", (uid, company(), role, point_id, kpi_pct, senior_id, senior_pct, json.dumps(perms)))
        if not had or had["role"] != role:  # сотруднику — сообщение и новая клавиатура с кнопкой «🧾 Продажи»
            import staff_text as st
            L = core.staff_lang(uid)
            c.execute("INSERT INTO outbox(chat_id, text, markup, via) VALUES(?, ?, 'staff_kb', 'staff')",
                      (uid, st.s(L, "shop_access", role=ROLES[role])))
    return True, f"{core.name(uid)}: {ROLES[role]}"


def staff_list() -> list:
    with core.db() as c:
        rows = {r["user_id"]: dict(r) for r in c.execute("SELECT * FROM shop_access WHERE company_id=?", (company(),))}
        logins = {r["user_id"]: r["login"] for r in c.execute("SELECT user_id, login FROM shop_logins")}
    out = []
    for uid in config.EMPLOYEES:
        r = rows.get(uid) or {}
        out.append({"id": uid, "name": core.name(uid), "role": r.get("role") or "none", "point_id": r.get("point_id"),
                    "kpi_pct": r.get("kpi_pct") or 0, "senior_id": r.get("senior_id"), "senior_pct": r.get("senior_pct") or 0,
                    "perms": json.loads(r.get("perms") or "[]"), "login": logins.get(uid) or ""})
    return out


# ---------- вход в приложение RADI ERP по логину и паролю ----------
# Логин и пароль задаёт владелец (Настройки ERP → сотрудник). Пароль хранится только как хэш.
# 5 неверных паролей подряд — вход по этому логину закрыт на 15 минут.

LOGIN_FAILS, LOGIN_LOCK_MIN = 5, 15


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 200_000).hex()


def set_login(uid: int, login: str, password: str):
    """Владелец задаёт сотруднику логин и пароль. Пустой логин — вход по паролю закрыт."""
    login = str(login or "").strip().lower()
    password = str(password or "")
    if not login:
        with core.db() as c:
            c.execute("DELETE FROM shop_logins WHERE user_id=?", (uid,))
        return True, f"{core.name(uid)}: вход по паролю закрыт"
    if not has_access(uid):
        return False, "Сначала дайте сотруднику роль в ERP."
    if not re.fullmatch(r"[a-z0-9._-]{3,32}", login):
        return False, "Логин — от 3 до 32 латинских букв / цифр (можно . _ -)."
    with core.db() as c:
        other = c.execute("SELECT user_id FROM shop_logins WHERE login=? AND user_id<>?", (login, uid)).fetchone()
        if other:
            return False, "Такой логин уже занят."
        old = c.execute("SELECT * FROM shop_logins WHERE user_id=?", (uid,)).fetchone()
        if not password:
            if not old:
                return False, "Введите пароль (не короче 6 символов)."
            c.execute("UPDATE shop_logins SET login=? WHERE user_id=?", (login, uid))
            return True, f"{core.name(uid)}: логин изменён"
        if len(password) < 6:
            return False, "Пароль — не короче 6 символов."
        salt = secrets.token_hex(16)
        c.execute("INSERT OR REPLACE INTO shop_logins(user_id, login, salt, hash, fails, locked_until, set_at) "
                  "VALUES(?, ?, ?, ?, 0, NULL, ?)", (uid, login, salt, _hash(password, salt), core.now().strftime(core.FMT)))
        # новый пароль — старые входы по паролю выходят
        c.execute("DELETE FROM app_sessions WHERE user_id=? AND platform='erp-pass'", (uid,))
    return True, f"{core.name(uid)}: логин и пароль сохранены"


def my_login(uid: int) -> str:
    with core.db() as c:
        r = c.execute("SELECT login FROM shop_logins WHERE user_id=?", (uid,)).fetchone()
    return r["login"] if r else ""


def change_my_password(uid: int, old: str, new: str):
    """Сотрудник сам меняет свой пароль (нужен старый). Логин задаёт владелец."""
    new = str(new or "")
    with core.db() as c:
        r = c.execute("SELECT * FROM shop_logins WHERE user_id=?", (uid,)).fetchone()
        if not r:
            return False, "У вас нет входа по логину и паролю — его даёт руководитель."
        if not hmac.compare_digest(_hash(str(old or ""), r["salt"]), r["hash"]):
            return False, "Старый пароль неверный."
        if len(new) < 6:
            return False, "Новый пароль — не короче 6 символов."
        salt = secrets.token_hex(16)
        c.execute("UPDATE shop_logins SET salt=?, hash=?, fails=0, locked_until=NULL, set_at=? WHERE user_id=?",
                  (salt, _hash(new, salt), core.now().strftime(core.FMT), uid))
    return True, "🔑 Пароль изменён"


def check_login(login: str, password: str):
    """(uid, None) — верно; (None, текст ошибки) — нет."""
    login = str(login or "").strip().lower()
    bad = "Неверный логин или пароль · Login yoki parol noto'g'ri"
    if not login or not password:
        return None, bad
    now = core.now()
    with core.db() as c:
        r = c.execute("SELECT * FROM shop_logins WHERE login=?", (login,)).fetchone()
        if not r:
            return None, bad
        if r["locked_until"] and r["locked_until"] > now.strftime(core.FMT):
            return None, f"Слишком много попыток — подождите {LOGIN_LOCK_MIN} минут · {LOGIN_LOCK_MIN} daqiqa kuting"
        if not hmac.compare_digest(_hash(str(password), r["salt"]), r["hash"]):
            fails = (r["fails"] or 0) + 1
            lock = (now + timedelta(minutes=LOGIN_LOCK_MIN)).strftime(core.FMT) if fails >= LOGIN_FAILS else None
            c.execute("UPDATE shop_logins SET fails=?, locked_until=? WHERE user_id=?", (0 if lock else fails, lock, r["user_id"]))
            return None, bad
        c.execute("UPDATE shop_logins SET fails=0, locked_until=NULL WHERE user_id=?", (r["user_id"],))
    if not has_access(r["user_id"]):
        return None, "Доступ к ERP закрыт · ERP ga kirish yopiq"
    return r["user_id"], None


def team_of(uid: int) -> list:
    """Прямые помощники старшего."""
    with core.db() as c:
        return [r["user_id"] for r in c.execute("SELECT user_id FROM shop_access WHERE senior_id=? AND company_id=?", (uid, company()))]


# ---------- точки и типы оплаты ----------

def points(active_only=False) -> list:
    with core.db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM shop_points WHERE company_id=?" + (" AND active=1" if active_only else "")
                                           + " ORDER BY id", (company(),))]


def save_point(pid, title, address, active=True):
    title = str(title or "").strip()[:80]
    if not title:
        return False, "Введите название точки."
    with core.db() as c:
        if pid:
            c.execute("UPDATE shop_points SET title=?, address=?, active=? WHERE id=? AND company_id=?",
                      (title, str(address or "")[:200], int(bool(active)), int(pid), company()))
        else:
            c.execute("INSERT INTO shop_points(title, address, company_id) VALUES(?, ?, ?)", (title, str(address or "")[:200], company()))
    return True, f"Точка «{title}» сохранена"


def pay_types(active_only=False) -> list:
    with core.db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM shop_pay_types" + (" WHERE active=1" if active_only else "")
                                           + " ORDER BY sort, id")]


def save_pay_type(tid, title, icon, kind, active=True):
    title, icon = str(title or "").strip()[:40], str(icon or "💳").strip()[:8] or "💳"
    if not title:
        return False, "Введите название типа оплаты."
    if kind not in PAY_KINDS:
        kind = "normal"
    with core.db() as c:
        if tid:
            c.execute("UPDATE shop_pay_types SET title=?, icon=?, kind=?, active=? WHERE id=?",
                      (title, icon, kind, int(bool(active)), int(tid)))
        else:
            n = c.execute("SELECT COALESCE(MAX(sort), 0) + 1 FROM shop_pay_types").fetchone()[0]
            c.execute("INSERT INTO shop_pay_types(title, icon, kind, sort, active) VALUES(?, ?, ?, ?, ?)",
                      (title, icon, kind, n, int(bool(active))))
    return True, f"Тип оплаты «{title}» сохранён"


# ---------- клиенты и балансы ----------

def _phone(p) -> str:
    d = re.sub(r"\D", "", str(p or ""))
    if len(d) == 9:
        d = "998" + d
    return "+" + d if len(d) >= 9 else ""


def birth_iso(v) -> str:
    """Дата рождения «ГГГГ-ММ-ДД» (или «ДД.ММ.ГГГГ») → «ГГГГ-ММ-ДД»; неверная — пустая строка."""
    v = str(v or "").strip()
    m = re.fullmatch(r"(\d{2})\.(\d{2})\.(\d{4})", v)
    if m:
        v = f"{m[3]}-{m[2]}-{m[1]}"
    try:
        d = datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        return ""
    return v if 1920 <= d.year <= core.now().year - 5 else ""


def _tail(p) -> str:
    return re.sub(r"\D", "", str(p or ""))[-9:]


def plus_pct() -> float:
    """XUPING: кэшбэк уровня Plus, % (настройки → plus_pct, по умолчанию 30)."""
    try:
        return float(settings().get("plus_pct", 30))
    except (TypeError, ValueError):
        return 30.0


def client_pct(c, cid, co=None):
    """% кэшбэка клиента: свой (shop_client_co.loyalty_pct) → Plus → None (общий из настроек)."""
    m = member(c, cid, co) if cid else None
    if m and m["loyalty_pct"] is not None:
        return m["loyalty_pct"]
    import erp_clients
    return plus_pct() if erp_clients.is_plus(c, cid, co) else None


def by_phone(c, phone, cols: str = "*"):
    """Клиент R-Kassa по номеру: сначала основной номер, потом второй (у клиента бывает два номера —
    по второму не заводить нового). None — нет."""
    tail = _tail(phone)
    if len(tail) < 9:
        return None
    return (c.execute(f"SELECT {cols} FROM shop_clients WHERE phone LIKE ? ORDER BY id LIMIT 1", ("%" + tail,)).fetchone()
            or c.execute(f"SELECT {cols} FROM shop_clients WHERE phone2 LIKE ? ORDER BY id LIMIT 1", ("%" + tail,)).fetchone())


def clients_page(q: str = "", offset: int = 0, limit: int = 50) -> dict:
    """Вкладка «Клиенты» в кабинете: клиенты RADI Kassa (shop_clients), поиск по номеру / имени, постранично."""
    q = str(q or "").strip()
    digits = re.sub(r"\D", "", q)
    where, args = ["1=1"], []
    if len(digits) >= 3:
        where.append("REPLACE(REPLACE(REPLACE(COALESCE(phone,''), ' ', ''), '-', ''), '+', '') LIKE ?")
        args.append("%" + digits[-9:] + "%")
    elif q:
        where.append("LOWER(COALESCE(name,'')) LIKE ?")
        args.append("%" + q.lower() + "%")
    W = " AND ".join(where)
    with core.db() as c:
        total = c.execute("SELECT COUNT(*) FROM shop_clients").fetchone()[0]
        in_bot = c.execute("SELECT COUNT(*) FROM clients").fetchone()[0]  # все клиенты бота, как раньше
        found = c.execute(f"SELECT COUNT(*) FROM shop_clients WHERE {W}", args).fetchone()[0]
        rows = c.execute(f"SELECT * FROM shop_clients WHERE {W} ORDER BY id DESC LIMIT ? OFFSET ?",
                         args + [limit, offset]).fetchall()
        ids = [r["id"] for r in rows]
        uids = [r["bot_uid"] for r in rows if r["bot_uid"]]
        bot_rows = {r["user_id"]: dict(r) for r in c.execute(
            "SELECT * FROM clients WHERE user_id IN (%s)" % ",".join("?" * len(uids)), uids)} if uids else {}
        bal, last = {}, {}
        if ids:
            ph = ",".join("?" * len(ids))
            bal = {r[0]: r[1] for r in c.execute(
                f"SELECT client_id, COALESCE(SUM(amount), 0) FROM shop_loyalty WHERE COALESCE(company_id, 1)=1 "
                f"AND client_id IN ({ph}) GROUP BY client_id", ids)}
            last = {r[0]: r[1] for r in c.execute(
                f"SELECT client_id, MAX(created_at) FROM shop_sales WHERE client_id IN ({ph}) GROUP BY client_id", ids)}
    items = []
    for r in rows:
        b = bot_rows.get(r["bot_uid"]) if r["bot_uid"] else None
        # статус — как раньше: у клиента бота из подписки на каналы (clients.tier); без бота — базовый
        tier = core.tier_of(b)  # без бота — базовый статус (как у клиентов без подписки)
        since_src = (b or {}).get("created_at") or r["created_at"]
        items.append({"name": r["name"] or "Без имени", "phone": r["phone"] or "", "birth": core._bday(r["birth"]),
                      "balance": round(bal.get(r["id"], 0) or 0), "last_tx": (last.get(r["id"]) or "")[:10],
                      "in_store": True, "store_id": None, "bot_id": r["bot_uid"], "tier": tier,
                      "since": core.parse(since_src).strftime("%d.%m.%Y") if since_src else "",
                      "lang": (b or {}).get("lang") or "", "imported": False})
    return {"items": items, "more": max(0, found - offset - len(rows)), "loaded_store": offset + len(rows),
            "total": total, "in_bot": in_bot, "src": "erp", "enabled": True, "status": {}}


def loyalty_balance(client_id: int, co=None) -> float:
    """Баллы клиента в компании (у каждой компании свои; co не указан — текущая)."""
    with core.db() as c:
        return round(c.execute("SELECT COALESCE(SUM(amount), 0) FROM shop_loyalty WHERE client_id=? AND COALESCE(company_id, 1)=?",
                               (client_id, co_of(co))).fetchone()[0], 2)


def frozen_bonuses(client_id: int, co=None) -> list:
    with core.db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM shop_bonus WHERE client_id=? AND status='frozen' AND COALESCE(company_id, 1)=? "
                                           "ORDER BY unfreeze_at", (client_id, co_of(co)))]


def find_client(phone: str) -> dict:
    """Клиент по номеру: из ERP, иначе подсказка имени из бота / базы магазина. {"found", "id", "name", ...}"""
    tail = _tail(phone)
    if len(tail) < 9:
        return {"found": False, "error": "Введите номер полностью"}
    with core.db() as c:
        r = by_phone(c, tail)
        if r:  # нашли по второму номеру — дальше работаем с основным
            phone, tail = r["phone"], _tail(r["phone"])
        m = member(c, r["id"]) if r else None
        if r and not m:  # человек есть только в другой компании — здесь он новый клиент (свой мир у каждой компании)
            r = None
        xp = company() == 1 or company() == billz_company()  # XUPING Bonus и BILLZ — клиенты XUPING
        bot = c.execute("SELECT * FROM clients WHERE phone LIKE ?", ("%" + tail,)).fetchone() if xp else None
        store = c.execute("SELECT * FROM billz_clients WHERE phone_tail=?", (tail,)).fetchone() if xp else None
    name = (r and r["name"]) or (bot and core.client_full_name(dict(bot))) or \
        (store and " ".join(x for x in (store["first_name"], store["last_name"]) if x)) or ""
    res = {"found": bool(r), "id": r["id"] if r else None, "phone": _phone(phone), "name": name,
           "in_bot": bool(bot), "tier": core.tier_title(core.tier_of(dict(bot))) if bot else None,
           "note": (r and r["note"]) or "", "birth": (r and r["birth"]) or "",
           "gender": (r and r["gender"]) or "", "phone2": (r and r["phone2"]) or "",
           "loyalty_pct": m["loyalty_pct"] if r else None}
    if r and res["loyalty_pct"] is None:  # Plus — 30% в баллы (если нет своего %)
        with core.db() as c:
            res["loyalty_pct"] = client_pct(c, r["id"])
        res["plus"] = res["loyalty_pct"] is not None
    if r:
        res["points"] = loyalty_balance(r["id"])
        fb = frozen_bonuses(r["id"])
        res["frozen"] = sum(b["amount"] for b in fb)
        res["frozen_until"] = fb[0]["unfreeze_at"][:10] if fb else None
        res["debt"] = client_debt(r["id"])  # активный долг — кассир видит при новой продаже
        import erp_clients
        ln = erp_clients.last_note(r["id"])  # последняя заметка — кассир видит при продаже
        res["last_note"] = {"text": ln["text"], "date": ln["date"], "by": ln["by"]} if ln else None
        try:  # статус Bronza / Silver / Gold — как в карточке клиента (кассир видит в новой продаже, владелец меняет)
            with core.db() as c:
                res["tier_erp"] = erp_clients.tier_info(erp_clients._tier_of(r, *erp_clients._tier_maps(c)))
            res["tiers"] = [erp_clients.tier_info(k) for k in config.CLIENT_TIERS]
        except Exception:  # noqa: BLE001
            logging.exception("ERP: статус клиента")
    else:
        res["points"], res["frozen"], res["frozen_until"] = 0, 0, None
    return res


def client_debt(cid: int):
    """Активный долг клиента в этой компании: {left, n, due, overdue_days} или None."""
    with core.db() as c:
        rows = [dict(x) for x in c.execute("SELECT s.id, s.debt_amount, s.debt_due, s.created_at, "
                                           "(SELECT COALESCE(SUM(amount), 0) FROM shop_debt_pays d WHERE d.sale_id=s.id) AS paid "
                                           "FROM shop_sales s WHERE s.client_id=? AND s.company_id=? AND s.status='ok' AND s.debt_amount>0",
                                           (int(cid), company()))]
    rows = [r for r in rows if r["debt_amount"] - r["paid"] >= 0.5]
    if not rows:
        return None
    due = min((r["debt_due"] or r["created_at"][:10]) for r in rows)
    late = (core.now().date() - datetime.strptime(due, "%Y-%m-%d").date()).days
    return {"left": round(sum(r["debt_amount"] - r["paid"] for r in rows), 2), "n": len(rows),
            "due": f"{due[8:10]}.{due[5:7]}.{due[:4]}", "overdue_days": max(0, late)}


def search_clients(q: str, limit: int = 20) -> list:
    """Гибкий поиск клиента: часть номера (от 3 цифр, в любом формате) или имя / фамилия.
    Ищет в ERP, в боте и в копии базы магазина; один номер — одна строка."""
    q = str(q or "").strip()
    digits = re.sub(r"\D", "", q)
    words = [w for w in re.split(r"\s+", re.sub(r"[\d+()\-]", " ", q).lower()) if len(w) >= 2]
    if len(digits) < 3 and not words:
        return []
    if len(digits) >= 3 and not words:
        part = digits[-9:] if len(digits) > 9 else digits
        cond = lambda col: (f"REPLACE(REPLACE(REPLACE({col}, ' ', ''), '-', ''), '+', '') LIKE ?", ["%" + part + "%"])
    else:
        cond = None
    out, seen = [], set()

    def add(phone, name, src, extra=None):
        tail = _tail(phone)
        if not tail or len(tail) < 9:
            return
        if tail in seen:
            for o in out:
                if o["tail"] == tail:
                    o["src"] = sorted(set(o["src"]) | {src})
                    if not o["name"] and name:
                        o["name"] = name
            return
        seen.add(tail)
        out.append(dict({"phone": _phone(phone), "tail": tail, "name": name or "", "src": [src]}, **(extra or {})))

    def name_ok(text):
        t = (text or "").lower()
        return all(w in t for w in words)
    with core.db() as c:
        mine = member_ids(c, with_hidden=True)
        xp = company() == 1 or company() == billz_company()  # XUPING Bonus и BILLZ — клиенты XUPING; у других компаний — только свои
        if cond:
            w, a = cond("phone")
            w2, a2 = cond("COALESCE(phone2, '')")
            rows = [r for r in c.execute(f"SELECT * FROM shop_clients WHERE {w} OR {w2}", a + a2) if r["id"] in mine][:50]
        else:
            rows = [r for r in c.execute("SELECT * FROM shop_clients") if r["id"] in mine and name_ok(r["name"])][:50]
        for r in rows:
            add(r["phone"], r["name"], "erp")
        if xp and cond:
            w, a = cond("phone")
            for r in c.execute(f"SELECT * FROM clients WHERE phone IS NOT NULL AND {w} LIMIT 50", a).fetchall():
                add(r["phone"], core.client_full_name(dict(r)), "bot")
        elif xp:
            for r in [r for r in c.execute("SELECT * FROM clients WHERE phone IS NOT NULL")
                      if name_ok(core.client_full_name(dict(r)) + " " + (r["username"] or ""))][:50]:
                add(r["phone"], core.client_full_name(dict(r)), "bot")
        if xp and cond:
            rows = c.execute("SELECT * FROM billz_clients WHERE phones LIKE ? LIMIT 50", ["%" + (digits[-9:] if len(digits) > 9 else digits) + "%"]).fetchall()
        elif xp:
            like = "%" + words[0] + "%"
            rows = [r for r in c.execute("SELECT * FROM billz_clients WHERE LOWER(COALESCE(first_name,'') || ' ' || COALESCE(last_name,'')) "
                                         "LIKE ? LIMIT 300", (like,)) if name_ok(f"{r['first_name'] or ''} {r['last_name'] or ''}")][:50]
            if not rows and words:  # LOWER() в SQLite не понимает кириллицу — проверим в Python
                rows = [r for r in c.execute("SELECT * FROM billz_clients") if name_ok(f"{r['first_name'] or ''} {r['last_name'] or ''}")][:50]
        else:
            rows = []
        for r in rows:
            add(r["phone"], " ".join(x for x in (r["first_name"], r["last_name"]) if x), "store")
        pts = balances(c)
        ids = {_tail(r["phone"]): r["id"] for r in c.execute("SELECT id, phone FROM shop_clients") if r["id"] in mine}
        import erp_clients
        chk = erp_clients.bot_check(c)  # «в боте / не в боте» под кэшбэком — бот своей компании
        byid = {r["id"]: r for r in c.execute("SELECT * FROM shop_clients") if r["id"] in mine}
    for o in out:
        o["points"] = round(pts.get(ids.get(o["tail"]), 0) or 0, 2)
        r_ = byid.get(ids.get(o["tail"]))
        o["in_bot"] = bool(r_ and chk(r_))
        if r_ and xp:  # статус клиента (Bronza / Plus / Silver) — метка в выборе клиента
            with core.db() as c2:
                o["tier"] = erp_clients.tier_one(c2, r_)
    # сначала точные совпадения номера, потом те, у кого есть имя
    out.sort(key=lambda o: (not (digits and o["tail"].endswith(digits[-9:])), not o["name"], o["name"].lower()))
    return out[:limit]


def recent_clients(uid: int, limit: int = 30) -> list:
    """Список под поиском клиента в продаже: последние покупатели (и новые клиенты) — сверху."""
    import erp_clients
    return [dict(o, tail=_tail(o["phone"]), src=["erp"]) for o in erp_clients.clients(uid, "", 0, limit)["items"]]


def _client_id(c, phone: str, name: str) -> int:
    tail = _tail(phone)
    r = by_phone(c, tail, "id, name")  # и по второму номеру — не заводить дубль
    bot = c.execute("SELECT user_id FROM clients WHERE phone LIKE ?", ("%" + tail,)).fetchone()
    if r:
        c.execute("UPDATE shop_clients SET hidden=0 WHERE id=? AND hidden=1", (r["id"],))  # снова купил — снова в списке
        add_member(c, r["id"])  # в этой компании — свой клиент (в другой мог быть и раньше)
        if name and not r["name"]:
            c.execute("UPDATE shop_clients SET name=? WHERE id=?", (name, r["id"]))
        if bot:
            c.execute("UPDATE shop_clients SET bot_uid=? WHERE id=?", (bot["user_id"], r["id"]))
        return r["id"]
    cid = c.execute("INSERT INTO shop_clients(phone, name, bot_uid, created_at) VALUES(?, ?, ?, ?)",
                    (_phone(phone), name or None, bot["user_id"] if bot else None,
                     core.now().strftime(core.FMT))).lastrowid
    add_member(c, cid)
    return cid


# ---------- продажа ----------

def _num(v) -> float:
    return round(float(str(v or 0).replace(" ", "").replace(",", ".")), 2)


# ---------- промокоды ----------
# Владелец создаёт промокод (скидка % или сумма, срок, лимит использований); кассир вводит его в продаже.

def promos() -> list:
    with core.db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM shop_promos ORDER BY active DESC, id DESC")]


def save_promo(d: dict):
    code = re.sub(r"\s+", "", str(d.get("code") or "")).upper()[:32]
    if d.get("id") and d.get("delete"):
        with core.db() as c:
            c.execute("DELETE FROM shop_promos WHERE id=?", (int(d["id"]),))
        return True, "Промокод удалён"
    if not re.fullmatch(r"[A-Z0-9А-ЯЁ_-]{3,32}", code):
        return False, "Промокод — от 3 букв / цифр, без пробелов."
    mode = "pct" if d.get("mode") == "pct" else "sum"
    try:
        value, max_uses = float(d.get("value") or 0), int(d.get("max_uses") or 0)
    except (TypeError, ValueError):
        return False, "Проверьте числа."
    if value <= 0 or (mode == "pct" and value > 100) or max_uses < 0:
        return False, "Скидка: больше 0 (процент — до 100)."
    until = str(d.get("until") or "")[:10] or None
    with core.db() as c:
        other = c.execute("SELECT id FROM shop_promos WHERE code=? AND id<>?", (code, int(d.get("id") or 0))).fetchone()
        if other:
            return False, "Такой промокод уже есть."
        if d.get("id"):
            c.execute("UPDATE shop_promos SET code=?, mode=?, value=?, max_uses=?, until=?, active=? WHERE id=?",
                      (code, mode, value, max_uses, until, int(bool(d.get("active", True))), int(d["id"])))
        else:
            c.execute("INSERT INTO shop_promos(code, mode, value, max_uses, until, created_at) VALUES(?, ?, ?, ?, ?, ?)",
                      (code, mode, value, max_uses, until, core.now().strftime(core.FMT)))
    return True, f"Промокод {code} сохранён"


def check_promo(code: str):
    """(промокод, None) — можно применить; (None, причина) — нет."""
    code = re.sub(r"\s+", "", str(code or "")).upper()
    with core.db() as c:
        r = c.execute("SELECT * FROM shop_promos WHERE code=?", (code,)).fetchone()
    if not r or not r["active"]:
        return None, "Промокод не найден."
    if r["until"] and r["until"] < core.now().strftime("%Y-%m-%d"):
        return None, "Срок промокода истёк."
    if r["max_uses"] and r["uses"] >= r["max_uses"]:
        return None, "Промокод уже использован максимальное число раз."
    return dict(r), None


def sale_when(uid: int, d: dict, allow_backdate: bool = False):
    """Дата продажи: сейчас или задним числом (d["date"] = ГГГГ-ММ-ДД, d["time"] = ЧЧ:ММ — необязательно).
    Задним числом — владелец, право «backdate» или продажа из чата (allow_backdate). Возвращает (datetime | None, ошибка)."""
    now = core.now()
    oa = d.get("_offline_ts")  # R-Kassa офлайн: момент продажи на устройстве (мс с 1970), переводим во время Ташкента
    if oa:
        try:
            from zoneinfo import ZoneInfo
            t = datetime.fromtimestamp(float(oa) / 1000, ZoneInfo(config.TIMEZONE)).replace(tzinfo=None, microsecond=0)
        except (TypeError, ValueError, OverflowError, OSError):
            t = None
        if t and now - timedelta(days=7) <= t <= now + timedelta(minutes=10):
            return min(t, now), ""
    bd = str(d.get("date") or "").strip()[:10]
    if not bd or bd == now.strftime("%Y-%m-%d"):
        return now, ""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", bd):
        return None, "Проверьте дату продажи."
    if bd > now.strftime("%Y-%m-%d"):
        return None, "Дата продажи не может быть в будущем."
    if not (allow_backdate or can(uid, "backdate")):
        return None, "Пробивать задним числом может только владелец (или кому он дал доступ в Настройках)."
    tm = str(d.get("time") or "").strip()[:5]
    if not re.fullmatch(r"\d{2}:\d{2}", tm):
        tm = now.strftime("%H:%M")
    try:
        return datetime.strptime(f"{bd} {tm}:{now.strftime('%S')}", core.FMT).replace(tzinfo=now.tzinfo), ""
    except ValueError:
        return None, "Проверьте дату продажи."


def create_sale(uid: int, d: dict, allow_backdate: bool = False):
    """Кассир вводит продажу. Возвращает (ok, msg, sale_id). d["date"] — задним числом (см. sale_when)."""
    me = staff_row(uid)
    if "sell" not in me.get("perms", []):
        return False, "Вводить продажи может только кассир.", None
    st = settings()
    try:
        amount = _num(d.get("amount"))
        spent = _num(d.get("points_spent"))
        pays = [(int(p["type_id"]), _num(p["amount"])) for p in (d.get("payments") or []) if _num(p.get("amount"))]
        loyalty_val = _num(d.get("loyalty_value"))
        bonus_val = _num(d.get("bonus_value"))
        frozen_val = _num(d.get("frozen_bonus"))
    except (TypeError, ValueError, KeyError):
        return False, "Проверьте суммы.", None
    try:
        disc_val = _num(d.get("discount_value"))
    except (TypeError, ValueError):
        return False, "Проверьте скидку.", None
    items = []  # товары из каталога в чеке (сумма товаров входит в amount)
    for it in (d.get("items") or [])[:200]:
        try:
            items.append({"id": str(it.get("id") or "")[:64], "name": str(it.get("name") or "")[:200], "sku": str(it.get("sku") or "")[:64],
                          "barcode": str(it.get("barcode") or "")[:64], "price": _num(it.get("price")), "qty": _num(it.get("qty")) or 1})
        except (TypeError, ValueError, AttributeError):
            return False, "Проверьте товары в корзине.", None
    if any(it["price"] < 0 or it["qty"] <= 0 for it in items) or sum(it["price"] * it["qty"] for it in items) > amount + 0.5:
        return False, "Проверьте товары в корзине.", None
    promo = None
    if d.get("promo"):  # скидку по промокоду считает сервер — подменить её в кабинете нельзя
        promo, why = check_promo(d.get("promo"))
        if not promo:
            return False, why, None
        d = dict(d, discount_mode=promo["mode"], discount_value=promo["value"])
        disc_val = promo["value"]
    discount = round(amount * disc_val / 100, 2) if d.get("discount_mode") == "pct" else disc_val
    if discount < 0 or discount > amount:
        return False, "Скидка не может быть больше суммы.", None
    total = round(amount - discount, 2)  # к оплате
    phone, seller = _phone(d.get("phone")), d.get("seller_id")
    if len(_tail(phone)) < 9:
        return False, "Введите номер клиента.", None
    if amount <= 0:
        return False, "Введите сумму покупки.", None
    try:
        seller = int(seller)
    except (TypeError, ValueError):
        return False, "Выберите продавца.", None
    if not core.employee(seller) and not core.is_admin(seller):
        return False, "Выберите продавца.", None
    # точка — магазин продавца; не указан — магазин кассира; иначе «Основной магазин» (первая активная точка)
    point_id = staff_row(seller).get("point_id") or me.get("point_id")
    if not point_id and d.get("point_id"):  # руководитель выбрал магазин («Сменить магазин»)
        try:
            pid = int(d.get("point_id"))
            point_id = pid if any(p["id"] == pid and p["active"] for p in points()) else None
        except (TypeError, ValueError):
            point_id = None
    if not point_id:
        with core.db() as c:
            r = c.execute("SELECT id FROM shop_points WHERE active=1 AND company_id=? ORDER BY id LIMIT 1", (company(),)).fetchone()
        point_id = r["id"] if r else None
    types = {t["id"]: t for t in pay_types()}
    if any(t not in types for t, _ in pays):
        return False, "Неизвестный тип оплаты.", None
    if spent < 0 or any(a < 0 for _, a in pays) or loyalty_val < 0 or bonus_val < 0:
        return False, "Суммы не могут быть отрицательными.", None
    nasiya = any(types[t]["kind"] == "nasiya" for t, _ in pays)
    if spent and not can(uid, "points"):
        return False, "Оплата баллами — только с доступом «Оплата баллами» (даёт владелец).", None
    if spent and nasiya:
        return False, "При рассрочке оплата баллами недоступна.", None
    if spent > total * st["spend_limit_pct"] / 100 + 0.5:
        return False, f"Баллами можно оплатить не больше {st['spend_limit_pct']:g}% покупки.", None
    if abs(sum(a for _, a in pays) + spent - total) > 0.5:
        fmt = lambda v: f"{v:,.0f}".replace(",", " ")
        return False, f"Оплата не сходится: к оплате {fmt(total)}, оплачено {fmt(sum(a for _, a in pays) + spent)} (вместе с баллами).", None
    loyalty_on = bool(d.get("loyalty_on")) and not nasiya  # рассрочка — баллы (2%) не начисляются, только замороженный бонус
    loyalty_mode = d.get("loyalty_mode") or "pct"  # pct / sum
    revenue = total - spent  # выручка для KPI — без скидки и без оплаченного баллами
    if loyalty_on:
        pct = loyalty_val if loyalty_mode == "pct" else None
        loyalty_amount = round(revenue * (pct if pct is not None else 0) / 100, 2) if loyalty_mode == "pct" else loyalty_val
        if pct is not None and pct > 100:
            return False, "Процент баллов — до 100.", None
    else:
        pct, loyalty_amount = None, 0.0
    bonus_mode = d.get("bonus_mode") or "sum"
    bonus_amount = round(total * bonus_val / 100, 2) if bonus_mode == "pct" else bonus_val
    # замороженный бонус — только при оплате рассрочкой (тип оплаты «❄︎ Рассрочка»: Uzum Nasiya, Variant, Iman, Anor Bank)
    if frozen_val < 0 or (frozen_val and not nasiya):
        return False, "Замороженный бонус — только при оплате рассрочкой (Uzum Nasiya, Variant, Iman, Anor Bank).", None
    freeze = frozen_val > 0
    contract = re.sub(r"\s+", " ", str(d.get("contract") or "")).strip()[:40] if nasiya else ""  # номер договора рассрочки
    try:
        exch_n = max(0, min(4, int(d.get("exch_n") or 0))) if nasiya else 0  # обменов по договору
    except (TypeError, ValueError):
        exch_n = 0
    bonus_got = bool(d.get("bonus_got"))
    bonus_amount = round(bonus_amount + frozen_val, 2)
    debt = sum(a for t, a in pays if types[t]["kind"] == "debt")
    debt_due = str(d.get("debt_due") or "")[:10]
    if debt and (not re.fullmatch(r"\d{4}-\d{2}-\d{2}", debt_due) or debt_due < core.now().strftime("%Y-%m-%d")):
        return False, "Продажа в долг: выберите дату, когда клиент оплатит.", None
    now, why = sale_when(uid, d, allow_backdate)
    if not now:
        return False, why, None
    birth = birth_iso(d.get("birth"))
    with core.db() as c:
        known = by_phone(c, phone, "id, birth")
        plus = False
        if known and company() == 1:
            import erp_clients
            plus = erp_clients.is_plus(c, known["id"])
            m_ = member(c, known["id"])
            # Plus: 30% в баллы, если у клиента нет своего % и кассир не менял % вручную (стоит общий)
            if plus and loyalty_on and loyalty_mode == "pct" and (not m_ or m_["loyalty_pct"] is None) \
                    and pct is not None and abs(pct - float(settings()["loyalty_pct"])) < 1e-9:
                pct = plus_pct()
                loyalty_amount = round(revenue * pct / 100, 2)
    with core.db() as c:
        cid = _client_id(c, phone, str(d.get("name") or "").strip()[:80])
        if birth and not (known and known["birth"]):
            c.execute("UPDATE shop_clients SET birth=? WHERE id=?", (birth, cid))
        # менеджер клиента: не назначен — им становится продавец первой продажи (владелец потом может сменить в карточке)
        c.execute("UPDATE shop_clients SET manager_id=? WHERE id=? AND manager_id IS NULL", (seller, cid))
        bal = c.execute("SELECT COALESCE(SUM(amount), 0) FROM shop_loyalty WHERE client_id=? AND COALESCE(company_id, 1)=?",
                        (cid, company())).fetchone()[0]  # баллы — только этой компании
        if spent > bal + 0.5:
            raise_msg = f"У клиента только {bal:,.0f} баллов.".replace(",", " ")
            return False, raise_msg, None
        sid = c.execute(
            "INSERT INTO shop_sales(company_id, point_id, cashier_id, seller_id, client_id, amount, points_spent, revenue, loyalty_on, "
            "loyalty_pct, loyalty_amount, bonus_amount, bonus_frozen, exchange, debt_amount, kpi_mode, note, created_at, discount, "
            "promo, rtoken, debt_due) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (company(), point_id, uid, seller, cid, amount, spent, revenue, int(loyalty_on), pct, loyalty_amount, bonus_amount,
             int(freeze and bonus_amount > 0), int(bool(d.get("exchange"))), debt, "pending" if debt else "now",
             str(d.get("note") or "")[:300], now.strftime(core.FMT), discount, promo["code"] if promo else None,
             secrets.token_urlsafe(12), debt_due if debt else None)).lastrowid
        if contract:
            c.execute("UPDATE shop_sales SET contract=? WHERE id=?", (contract, sid))
        if exch_n or bonus_got:  # обмены по договору (0–4) и «Бонус получен» — exchanges.py
            c.execute("UPDATE shop_sales SET exch_total=?, bonus_got=? WHERE id=?", (exch_n, int(bonus_got), sid))
        if company() == 1:
            import erp_clients
            plus = plus or erp_clients.is_plus(c, cid)
            c.execute("UPDATE shop_sales SET tier_at=? WHERE id=?", ("plus" if plus else erp_clients.tier_one(
                c, c.execute("SELECT * FROM shop_clients WHERE id=?", (cid,)).fetchone()), sid))
            if plus and not exch_n:  # Plus: 1 обмен на каждую покупку — 30 дней, в день обмена (пятница), по QR
                c.execute("UPDATE shop_sales SET exch_total=1, exch_used=0, exch_plus=1 WHERE id=?", (sid,))
        if promo:
            c.execute("UPDATE shop_promos SET uses=uses+1 WHERE id=?", (promo["id"],))
        for t, a in pays:
            c.execute("INSERT INTO shop_sale_pay(sale_id, pay_type_id, amount) VALUES(?, ?, ?)", (sid, t, a))
        for it in items:
            c.execute("INSERT INTO shop_sale_items(sale_id, product_id, name, sku, barcode, price, qty) VALUES(?, ?, ?, ?, ?, ?, ?)",
                      (sid, it["id"], it["name"], it["sku"], it["barcode"], it["price"], it["qty"]))
        if spent:
            c.execute("INSERT INTO shop_loyalty(client_id, amount, kind, sale_id, created_at) VALUES(?, ?, 'spend', ?, ?)",
                      (cid, -spent, sid, now.strftime(core.FMT)))
        if loyalty_amount:
            c.execute("INSERT INTO shop_loyalty(client_id, amount, kind, sale_id, created_at) VALUES(?, ?, 'earn', ?, ?)",
                      (cid, loyalty_amount, sid, now.strftime(core.FMT)))
        if freeze:  # рассрочка — заморожен на 210 дней, потом сам переходит в баллы (daily → auto_unfreeze)
            c.execute("INSERT INTO shop_bonus(client_id, sale_id, amount, unfreeze_at, contract) VALUES(?, ?, ?, ?, ?)",
                      (cid, sid, frozen_val, (now + timedelta(days=FREEZE_DAYS)).strftime(core.FMT), str(d.get("contract") or "").strip()))
            if bonus_got:  # бонус уже выдан клиенту — в баллы не перейдёт
                c.execute("UPDATE shop_bonus SET status='given', released_at=?, released_by=? WHERE sale_id=? AND status='frozen'",
                          (now.strftime(core.FMT), uid, sid))
        if bonus_amount - frozen_val > 0.005:  # обычный бонус сразу становится баллами
            c.execute("INSERT INTO shop_loyalty(client_id, amount, kind, sale_id, created_at) VALUES(?, ?, 'bonus', ?, ?)",
                      (cid, round(bonus_amount - frozen_val, 2), sid, now.strftime(core.FMT)))
        bot_uid = c.execute("SELECT bot_uid FROM shop_clients WHERE id=?", (cid,)).fetchone()["bot_uid"]
        if d.get("draft_id"):  # провели отложенную — черновик больше не нужен
            c.execute("DELETE FROM shop_drafts WHERE id=?", (int(d["draft_id"]),))
    if settings()["client_live"] and bot_uid and company() == 1:  # XUPING Bonus — только покупки XUPING
        _notify_sale(bot_uid, sid)
    else:  # XUPING Bonus «пробно из ERP» (владелец включил клиенту): продажа XUPING — «спасибо за покупку» сразу
        try:
            import erp_testbot
            with core.db() as c:
                sco = c.execute("SELECT company_id FROM shop_sales WHERE id=?", (sid,)).fetchone()[0]
            erp_testbot.mark_new(cid, sco)  # «все клиенты XUPING → ERP» — и новый клиент тоже
            if sco == erp_testbot.XUPING_CO:
                # без BILLZ (config.CLIENT_BILLZ=False) — всем клиентам XUPING в боте; иначе — только «пробно» вручную
                tuid = (erp_testbot.xp_bot_uid(cid) if not core.client_billz()
                        else erp_testbot.trial_bot_uid(cid, manual_only=True))
                if tuid:
                    _notify_sale(tuid, sid, erp_testbot.XUPING_CO)
        except Exception:  # noqa: BLE001 — продажа уже сохранена
            logging.exception("XUPING Bonus пробно: спасибо за покупку")
    try:  # XUPING: набрал «Минимум покупок для Silver» — открыть «🥈 Повышение до Silver» (после «спасибо за покупку»)
        if company() == 1:
            import erp_clients
            erp_clients.silver_auto(cid)
    except Exception:  # noqa: BLE001 — продажа уже сохранена
        logging.exception("XUPING: авто Silver после продажи")
    try:  # тестовый бот «XUPING Bonus TEST» (данные ERP) — «спасибо за покупку» сразу
        import erp_testbot
        erp_testbot.notify_sale(sid)
    except Exception:  # noqa: BLE001 — продажа уже сохранена
        logging.exception("ERP тест-бот")
    return True, f"🧾 Продажа №{sid} сохранена", sid


# ---------- удаление продажи (владелец или право «Удалять продажи») ----------
# Продажа целиком уходит в архив shop_sales_deleted (снимок JSON: продажа, оплаты, товары, баллы, бонусы, погашения),
# из рабочих таблиц удаляется: баллы, замороженный бонус и долг клиента — как до продажи; во всех списках и отчётах её нет.
_SALE_LINKED = ("shop_sale_pay", "shop_sale_items", "shop_loyalty", "shop_bonus", "shop_debt_pays")


def delete_sale(uid: int, sid: int, reason: str = ""):
    if not can(uid, "delete"):
        return False, "Удалять продажи может только владелец (или кому он дал доступ в Настройках)."
    reason = re.sub(r"\s+", " ", str(reason or "")).strip()[:300]
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS shop_sales_deleted(id INTEGER PRIMARY KEY, sale_id INTEGER, company_id INTEGER, "
                  "client_id INTEGER, amount REAL, data TEXT, reason TEXT, by_uid INTEGER, created_at TEXT)")
        s = c.execute("SELECT * FROM shop_sales WHERE id=? AND company_id=?", (int(sid), company())).fetchone()
        if not s:
            return False, "Продажа не найдена."
        snap = {"sale": dict(s)}
        for t in _SALE_LINKED:
            try:
                snap[t] = [dict(r) for r in c.execute(f"SELECT * FROM {t} WHERE sale_id=?", (s["id"],))]
            except Exception:  # noqa: BLE001 — таблицы может не быть (старая база)
                snap[t] = []
        c.execute("INSERT INTO shop_sales_deleted(sale_id, company_id, client_id, amount, data, reason, by_uid, created_at) "
                  "VALUES(?, ?, ?, ?, ?, ?, ?, ?)", (s["id"], s["company_id"], s["client_id"], (s["amount"] or 0) - (s["discount"] or 0),
                                                     json.dumps(snap, ensure_ascii=False, default=str), reason, uid, core.now().strftime(core.FMT)))
        for t in _SALE_LINKED:
            try:
                c.execute(f"DELETE FROM {t} WHERE sale_id=?", (s["id"],))
            except Exception:  # noqa: BLE001
                pass
        c.execute("DELETE FROM shop_sales WHERE id=?", (s["id"],))
    logging.info("ERP: продажа %s удалена (%s): %s", sid, uid, reason)
    return True, f"🗑 Продажа №{sid} удалена"


# ---------- редактирование продажи (как в BILLZ: «Детали» и «Оплата»; только руководитель — config.ADMINS) ----------
# Сумма и товары не меняются. Можно: дата и время, клиент, продавец, заметка, типы оплаты и их суммы.
# Баллы / бонус / погашения долга этой продажи переходят к новому клиенту; дата баллов и срок заморозки — от новой даты.
# Каждое изменение — в журнале shop_sale_edits (было / стало).

def can_edit_sale(uid: int) -> bool:
    return uid in config.ADMINS


def edit_sale(uid: int, sid: int, d: dict):
    if not can_edit_sale(uid):
        return False, "Редактировать продажи может только руководитель."
    fmt = lambda v: f"{v:,.0f}".replace(",", " ")
    with core.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS shop_sale_edits(id INTEGER PRIMARY KEY, sale_id INTEGER, by_uid INTEGER, "
                  "before TEXT, after TEXT, created_at TEXT)")
        s = c.execute("SELECT * FROM shop_sales WHERE id=? AND company_id=?", (int(sid), company())).fetchone()
        if not s:
            return False, "Продажа не найдена."
        s = dict(s)
        if (s.get("status") or "ok") != "ok":
            return False, "Изменить можно только обычную продажу."
        old_pays = [dict(r) for r in c.execute("SELECT pay_type_id, amount FROM shop_sale_pay WHERE sale_id=?", (s["id"],))]
        # дата и время
        when = s["created_at"]
        if d.get("date") or d.get("time"):
            dt_s = (str(d.get("date") or when[:10]) + " " + str(d.get("time") or when[11:19]))[:19]
            if len(dt_s) == 16:
                dt_s += ":00"
            try:
                t = datetime.strptime(dt_s, core.FMT)
            except ValueError:
                return False, "Проверьте дату и время."
            if t > core.now().replace(tzinfo=None) + timedelta(minutes=5):
                return False, "Дата продажи не может быть в будущем."
            when = t.strftime(core.FMT)
        # продавец
        seller = s["seller_id"]
        if d.get("seller_id") not in (None, ""):
            try:
                seller = int(d.get("seller_id"))
            except (TypeError, ValueError):
                return False, "Выберите продавца."
            if not core.employee(seller) and not core.is_admin(seller):
                return False, "Выберите продавца."
        # клиент (только из списка клиентов)
        client = s["client_id"]
        if d.get("client_id") not in (None, ""):
            try:
                client = int(d.get("client_id"))
            except (TypeError, ValueError):
                return False, "Выберите клиента."
            if not c.execute("SELECT 1 FROM shop_clients WHERE id=?", (client,)).fetchone():
                return False, "Клиент не найден."
        note = s.get("note") or ""
        if d.get("note") is not None:
            note = re.sub(r"[ \t]+", " ", str(d.get("note"))).strip()[:300]
        # оплата
        types = {t["id"]: t for t in pay_types()}
        pays = [(int(p["pay_type_id"]), round(_num(p["amount"]), 2)) for p in old_pays]
        if d.get("payments") is not None:
            try:
                pays = [(int(p["type_id"]), round(_num(p["amount"]), 2)) for p in d.get("payments") or [] if _num(p.get("amount"))]
            except (TypeError, ValueError, KeyError):
                return False, "Проверьте суммы оплаты."
            if any(t not in types for t, _ in pays):
                return False, "Неизвестный тип оплаты."
            merged = {}  # один тип оплаты — одной строкой
            for t, a in pays:
                merged[t] = round(merged.get(t, 0) + a, 2)
            pays = list(merged.items())
            if any(a < 0 for _, a in pays):
                return False, "Суммы не могут быть отрицательными."
            total = round((s["amount"] or 0) - (s.get("discount") or 0) - (s.get("points_spent") or 0), 2)
            if abs(sum(a for _, a in pays) - total) > 0.5:
                return False, f"Оплата не сходится: нужно {fmt(total)}, указано {fmt(sum(a for _, a in pays))}."
        pay_edit = d.get("payments") is not None
        if pay_edit:  # оплату не трогали — долг и бонус как были (у перенесённых из BILLZ продаж строк оплаты может не быть)
            nasiya = any(types.get(t, {}).get("kind") == "nasiya" for t, _ in pays)
            frozen = c.execute("SELECT COUNT(*) FROM shop_bonus WHERE sale_id=? AND status='frozen'", (s["id"],)).fetchone()[0]
            if frozen and not nasiya:
                return False, "У продажи замороженный бонус — оставьте оплату рассрочкой (Uzum Nasiya и т.п.)."
            debt = round(sum(a for t, a in pays if types.get(t, {}).get("kind") == "debt"), 2)
        else:
            debt = s.get("debt_amount") or 0
        repaid = c.execute("SELECT COALESCE(SUM(amount), 0) FROM shop_debt_pays WHERE sale_id=?", (s["id"],)).fetchone()[0]
        if pay_edit and debt + 0.5 < repaid:
            return False, f"Клиент уже погасил {fmt(repaid)} по этой продаже — «В долг» не может быть меньше."
        due = s.get("debt_due")
        if debt:
            due = str(d.get("debt_due") or due or "")[:10]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
                return False, "Продажа в долг: выберите дату, когда клиент оплатит."
        else:
            due = None
        if client != s["client_id"] and (s.get("points_spent") or 0) > 0:
            bal = c.execute("SELECT COALESCE(SUM(amount), 0) FROM shop_loyalty WHERE client_id=? AND COALESCE(company_id, 1)=?",
                            (client, s["company_id"] or 1)).fetchone()[0]
            if bal + 0.5 < s["points_spent"]:
                return False, f"Продажа оплачена баллами ({fmt(s['points_spent'])}), а у нового клиента только {fmt(bal)}."
        before = {"created_at": s["created_at"], "seller_id": s["seller_id"], "client_id": s["client_id"], "note": s.get("note") or "",
                  "pays": [[p["pay_type_id"], p["amount"]] for p in old_pays], "debt_amount": s.get("debt_amount") or 0, "debt_due": s.get("debt_due")}
        after = {"created_at": when, "seller_id": seller, "client_id": client, "note": note, "pays": [list(p) for p in pays],
                 "debt_amount": debt, "debt_due": due}
        if json.dumps(before, sort_keys=True, default=str) == json.dumps(after, sort_keys=True, default=str):
            return True, "Ничего не изменилось."
        point_id = s["point_id"]
        if seller != s["seller_id"]:  # магазин продажи — магазин продавца (как при вводе продажи)
            point_id = staff_row(seller).get("point_id") or point_id
        c.execute("UPDATE shop_sales SET created_at=?, seller_id=?, client_id=?, note=?, debt_amount=?, debt_due=?, point_id=? "
                  "WHERE id=?", (when, seller, client, note, debt, due, point_id, s["id"]))
        if pay_edit:
            c.execute("UPDATE shop_sales SET kpi_mode=? WHERE id=?", ("pending" if debt - repaid > 0.5 else "now", s["id"]))
        if pay_edit:
            c.execute("DELETE FROM shop_sale_pay WHERE sale_id=?", (s["id"],))
            for t, a in pays:
                c.execute("INSERT INTO shop_sale_pay(sale_id, pay_type_id, amount) VALUES(?, ?, ?)", (s["id"], t, a))
        if client != s["client_id"]:
            for t in ("shop_loyalty", "shop_bonus", "shop_debt_pays"):
                c.execute(f"UPDATE {t} SET client_id=? WHERE sale_id=?", (client, s["id"]))
        if when != s["created_at"]:
            c.execute("UPDATE shop_loyalty SET created_at=? WHERE sale_id=? AND kind IN ('earn', 'spend', 'bonus')", (when, s["id"]))
            import exchanges
            fm = s["freeze_m"] if "freeze_m" in s.keys() else None  # срок разморозки договора (7 / 13 мес)
            c.execute("UPDATE shop_bonus SET unfreeze_at=? WHERE sale_id=? AND status='frozen'",
                      ((datetime.strptime(when, core.FMT) + timedelta(days=exchanges.freeze_days(fm))).strftime(core.FMT), s["id"]))
        c.execute("INSERT INTO shop_sale_edits(sale_id, by_uid, before, after, created_at) VALUES(?, ?, ?, ?, ?)",
                  (s["id"], uid, json.dumps(before, ensure_ascii=False, default=str), json.dumps(after, ensure_ascii=False, default=str),
                   core.now().strftime(core.FMT)))
    logging.info("ERP: продажа %s изменена (%s)", sid, uid)
    return True, f"✏️ Продажа №{sid} изменена"


def receipt_link_token(sid: int, uid: int) -> str:
    """Секретная ссылка на чек (тем, кто видит эту продажу); у старых / перенесённых продаж её нет — создаём."""
    who = visible_sellers(uid)
    with core.db() as c:
        r = c.execute("SELECT rtoken, seller_id, cashier_id FROM shop_sales WHERE id=? AND company_id=?", (int(sid), company())).fetchone()
        if not r or (who is not None and r["seller_id"] not in who and r["cashier_id"] != uid):
            return ""
        if r["rtoken"]:
            return r["rtoken"]
        tok = secrets.token_urlsafe(12)
        c.execute("UPDATE shop_sales SET rtoken=? WHERE id=?", (tok, int(sid)))
        return tok


def deleted_sales(uid: int, limit: int = 200) -> list:
    if not can(uid, "delete"):
        return []
    with core.db() as c:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='shop_sales_deleted'").fetchone():
            return []
        rows = [dict(r) for r in c.execute("SELECT d.*, sc.name AS client_name, sc.phone AS client_phone FROM shop_sales_deleted d "
                                           "LEFT JOIN shop_clients sc ON sc.id=d.client_id WHERE d.company_id=? ORDER BY d.id DESC LIMIT ?",
                                           (company(), limit))]
    out = []
    for r in rows:
        snap = json.loads(r["data"] or "{}")
        s = snap.get("sale") or {}
        ca = s.get("created_at") or ""
        out.append({"id": r["id"], "sale_id": r["sale_id"], "amount": r["amount"], "client": r["client_name"] or r["client_phone"] or "—",
                    "sale_date": f"{ca[8:10]}.{ca[5:7]}.{ca[:4]} {ca[11:16]}" if ca else "", "reason": r["reason"] or "",
                    "by": core.name(r["by_uid"]) if r["by_uid"] else "", "at": f"{r['created_at'][8:10]}.{r['created_at'][5:7]}.{r['created_at'][:4]} {r['created_at'][11:16]}",
                    "items": [i.get("name") for i in snap.get("shop_sale_items") or []],
                    "loyalty": round(sum(x.get("amount") or 0 for x in snap.get("shop_loyalty") or []), 2),
                    "debt": s.get("debt_amount") or 0})
    return out


def sale_token(sid: int) -> str:
    with core.db() as c:
        r = c.execute("SELECT rtoken FROM shop_sales WHERE id=?", (int(sid),)).fetchone()
    return (r["rtoken"] or "") if r else ""


def receipt(token: str):
    """Чек продажи по секретной ссылке (для клиента): магазин, товары, суммы, оплаты, баллы."""
    if not token or len(token) < 10:
        return None
    with core.db() as c:
        r = c.execute("SELECT s.*, sc.name AS client_name, sc.phone AS client_phone, p.title AS point, p.address FROM shop_sales s "
                      "LEFT JOIN shop_clients sc ON sc.id=s.client_id LEFT JOIN shop_points p ON p.id=s.point_id "
                      "WHERE s.rtoken=?", (str(token),)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["items"] = [dict(x) for x in c.execute("SELECT * FROM shop_sale_items WHERE sale_id=?", (d["id"],))]
        d["pays"] = [dict(x) for x in c.execute("SELECT sp.amount, t.title FROM shop_sale_pay sp LEFT JOIN shop_pay_types t "
                                                 "ON t.id=sp.pay_type_id WHERE sale_id=?", (d["id"],))]
        d["balance"] = c.execute("SELECT COALESCE(SUM(amount), 0) FROM shop_loyalty WHERE client_id=? AND COALESCE(company_id, 1)=?",
                                 (d["client_id"], d["company_id"] or 1)).fetchone()[0]
    d["seller"] = core.name(d["seller_id"]) if d["seller_id"] else ""
    ph = d.get("client_phone") or ""
    d["client_phone"] = ph[:-7] + "***" + ph[-4:] if len(ph) > 8 else ph  # в чеке номер скрыт
    return d


def _add_months(t: datetime, n: int) -> datetime:
    m = t.month - 1 + n
    y, m = t.year + m // 12, m % 12 + 1
    for day in (t.day, 30, 29, 28):
        try:
            return t.replace(year=y, month=m, day=day)
        except ValueError:
            continue
    return t + timedelta(days=30 * n)


def _money(v, lang) -> str:
    return f"{int(round(v or 0)):,}".replace(",", " ") + " " + i18n.t(lang, "currency")


def _notify_sale(bot_uid: int, sid: int, co: int = None) -> None:
    """«Спасибо за покупку» из ERP: сумма, начислено, баланс баллов, замороженный бонус.
    co — баланс только по этой компании (XUPING Bonus «пробно из ERP»)."""
    with core.db() as c:
        s = c.execute("SELECT * FROM shop_sales WHERE id=?", (sid,)).fetchone()
        cl = c.execute("SELECT * FROM clients WHERE user_id=?", (bot_uid,)).fetchone()
    if not s or not cl:
        return
    lang = i18n.lang_of(cl["lang"])
    name = core.client_first_name(dict(cl)) or {"uz": "Hurmatli mijoz", "ru": "Дорогой клиент", "en": "Dear customer"}[lang]
    if co:
        import erp_testbot
        bal = erp_testbot.points(s["client_id"], co)
    else:
        bal = loyalty_balance(s["client_id"], s["company_id"] or 1)
    text = i18n.t(lang, "thanks_purchase", name=name, sum=_money(s["amount"] - (s["discount"] or 0) if co else s["amount"], lang), bonus=_money(bal, lang))
    extra = []
    if s["loyalty_amount"]:
        extra.append(i18n.t(lang, "erp_earned", sum=_money(s["loyalty_amount"], lang)))
    if s["points_spent"]:
        extra.append(i18n.t(lang, "erp_spent", sum=_money(s["points_spent"], lang)))
    with core.db() as c:
        b = c.execute("SELECT amount, unfreeze_at FROM shop_bonus WHERE sale_id=?", (sid,)).fetchone()
    if b:
        extra.append(i18n.t(lang, "erp_frozen", sum=_money(b["amount"], lang), date=b["unfreeze_at"][8:10] + "." +
                            b["unfreeze_at"][5:7] + "." + b["unfreeze_at"][:4]))
    if extra:
        text += "\n" + "\n".join(extra)
    if co and (s["debt_amount"] or 0) > 0:  # покупка в долг — сразу общий долг и по покупкам (как при оплате долга)
        try:
            import erp_testbot
            L = lang if lang in erp_testbot.T else ("ru" if lang == "en" else "uz")
            block = re.sub(r"</?(b|i|code)>", "", erp_testbot.debt_block(s["client_id"], L, co) or "")
            if block:
                text += "\n\n" + block
        except Exception:  # noqa: BLE001 — «спасибо» уйдёт и без долга
            logging.exception("XUPING Bonus: долг в «спасибо за покупку»")
    with core.db() as c:
        c.execute("INSERT INTO outbox(chat_id, text, via) VALUES(?, ?, 'client')", (bot_uid, text))


def visible_sellers(uid: int):
    """Чьи продажи видит сотрудник: владелец — все (None), старший — свои + прямых помощников, остальные — свои
    (кассир — ещё и введённые им)."""
    me = staff_row(uid)
    if me.get("role") == "owner":
        return None
    ids = {uid}
    if me.get("role") == "senior":
        ids |= set(team_of(uid))
    return ids


def sale_net(r) -> float:
    """Сколько денег продажа принесла (в продажи магазина и продавца): без скидки и без части «в долг».
    Погашение долга — его сумма (в день погашения)."""
    if r.get("status") == "repay":
        return r["amount"]
    return (r["amount"] or 0) - (r.get("discount") or 0) - (r.get("debt_amount") or 0)


def sales_list(uid: int, day_from: str = None, day_to: str = None, limit: int = 300, q: str = "", point_id=None,
               repays_on: bool = True) -> list:
    t = core.now()
    day_from = day_from or t.strftime("%Y-%m-%d")
    day_to = day_to or day_from
    who = visible_sellers(uid)
    with core.db() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT s.*, sc.name AS client_name, sc.phone AS client_phone, p.title AS point FROM shop_sales s "
            "LEFT JOIN shop_clients sc ON sc.id=s.client_id LEFT JOIN shop_points p ON p.id=s.point_id "
            "WHERE s.company_id=? AND substr(s.created_at, 1, 10) BETWEEN ? AND ? ORDER BY s.created_at DESC, s.id DESC LIMIT ?",
            (company(), day_from, day_to, limit))]
        pays = {}
        for r in c.execute("SELECT sp.*, t.title, t.icon, t.kind FROM shop_sale_pay sp LEFT JOIN shop_pay_types t ON t.id=sp.pay_type_id "
                           "WHERE sale_id IN (%s)" % ",".join(str(r["id"]) for r in rows) if rows else "SELECT 1 WHERE 0"):
            pays.setdefault(r["sale_id"], []).append({"title": r["title"], "icon": r["icon"], "amount": r["amount"], "kind": r["kind"],
                                                     "type_id": r["pay_type_id"]})
        # погашения долгов за период — это деньги, полученные в день погашения (продажа в долг до оплаты продажей не считается)
        repays = [dict(r) for r in c.execute(
            "SELECT d.id AS pay_id, d.amount AS pay_amount, d.created_at AS pay_at, d.by_uid, d.note AS pay_note, t.title AS ptitle, "
            "t.icon AS picon, s.*, sc.name AS client_name, sc.phone AS client_phone, p.title AS point FROM shop_debt_pays d "
            "JOIN shop_sales s ON s.id=d.sale_id LEFT JOIN shop_pay_types t ON t.id=d.pay_type_id "
            "LEFT JOIN shop_clients sc ON sc.id=s.client_id LEFT JOIN shop_points p ON p.id=s.point_id "
            "WHERE s.company_id=? AND substr(d.created_at, 1, 10) BETWEEN ? AND ?", (company(), day_from, day_to))] if repays_on else []
        items = {}
        if rows:
            for r in c.execute("SELECT * FROM shop_sale_items WHERE sale_id IN (%s)" % ",".join(str(r["id"]) for r in rows)):
                items.setdefault(r["sale_id"], []).append({"name": r["name"], "sku": r["sku"], "price": r["price"], "qty": r["qty"],
                                                          "barcode": r["barcode"]})
    out = []
    q = str(q or "").strip().lower()
    for r in rows:
        if who is not None and r["seller_id"] not in who and r["cashier_id"] != uid:
            continue
        if point_id and r["point_id"] != int(point_id):
            continue
        r["seller"] = core.name(r["seller_id"]) if r["seller_id"] else (r.get("seller_name") or "—")
        r["cashier"] = core.name(r["cashier_id"]) if r["cashier_id"] else "—"
        r["pays"] = pays.get(r["id"], [])
        r["items"] = items.get(r["id"], [])
        r["time"] = r["created_at"][11:16]
        r["date"] = r["created_at"][8:10] + "." + r["created_at"][5:7] + "." + r["created_at"][:4]
        r["net"] = sale_net(r) if r["status"] == "ok" else 0
        if q and q not in f"{r['id']} {r['client_name'] or ''} {r['client_phone'] or ''} {r['seller']} {r['cashier']} {r.get('contract') or ''}".lower():
            continue
        out.append(r)
    for d in repays:
        if who is not None and d["seller_id"] not in who and d["cashier_id"] != uid:
            continue
        if point_id and d["point_id"] != int(point_id):
            continue
        r = {"id": "П" + str(d["pay_id"]), "status": "repay", "sale_id": d["id"], "sale_date": d["created_at"][8:10] + "." + d["created_at"][5:7]
             + "." + d["created_at"][:4], "amount": d["pay_amount"], "discount": 0, "debt_amount": 0, "points_spent": 0, "loyalty_amount": 0,
             "bonus_amount": 0, "bonus_frozen": 0, "exchange": 0, "revenue": d["pay_amount"], "seller_id": d["seller_id"],
             "cashier_id": d["by_uid"], "client_id": d["client_id"], "client_name": d["client_name"], "client_phone": d["client_phone"],
             "point_id": d["point_id"], "point": d["point"], "created_at": d["pay_at"], "note": d["pay_note"] or "",
             "pays": [{"title": d["ptitle"] or "", "icon": d["picon"] or "💵", "amount": d["pay_amount"], "kind": "normal"}], "items": []}
        r["seller"] = core.name(r["seller_id"]) if r["seller_id"] else "—"
        r["cashier"] = core.name(r["cashier_id"]) if r["cashier_id"] else "—"
        r["time"], r["date"] = d["pay_at"][11:16], d["pay_at"][8:10] + "." + d["pay_at"][5:7] + "." + d["pay_at"][:4]
        r["net"] = r["amount"]
        if q and q not in f"{r['sale_id']} {r['client_name'] or ''} {r['client_phone'] or ''} {r['seller']} долг погашение".lower():
            continue
        out.append(r)
    out.sort(key=lambda r: r["created_at"] or "", reverse=True)  # строго по времени, как в BILLZ (одна минута — больший номер выше)
    return out


def billz_sales_list(day_from: str = None, day_to: str = None, q: str = "", point_id=None) -> list:
    """Продажи из BILLZ (копия) в том же виде, что и наши, — для транзакций, главной и сверки."""
    if company() != billz_company():  # копия BILLZ — только у компании, к которой подключён BILLZ
        return []
    t = core.now()
    day_from = day_from or t.strftime("%Y-%m-%d")
    day_to = day_to or day_from
    with core.db() as c:
        rows = c.execute("SELECT * FROM billz_sales WHERE substr(date, 1, 10) BETWEEN ? AND ? ORDER BY date DESC",
                         (day_from, day_to)).fetchall()
        pts = {r["billz_id"]: dict(r) for r in c.execute("SELECT * FROM shop_points WHERE billz_id IS NOT NULL")}
        icons = {(r["title"] or "").lower(): r["icon"] for r in c.execute("SELECT title, icon FROM shop_pay_types")}
    q = str(q or "").strip().lower()
    out = []
    for r in rows:
        pt = pts.get(r["shop_id"]) or {}
        if point_id and pt.get("id") != int(point_id):
            continue
        typ = r["order_type"] or "SALE"
        total = r["total"] or 0
        pays = [{"title": p["name"] or "—", "icon": icons.get((p["name"] or "").lower(), "💳"), "amount": p["sum"]}
                for p in json.loads(r["payments"] or "[]")]
        d = {"id": r["external_id"] or r["order_id"][:8], "source": "billz", "point_id": pt.get("id"), "point": pt.get("title") or r["shop_name"],
             "client_name": r["customer_name"] or "", "client_phone": "", "seller": r["sellers"] or "—", "cashier": r["cashier"] or "—",
             "amount": total, "discount": 0, "revenue": total, "points_spent": 0, "loyalty_amount": 0, "bonus_amount": 0,
             "bonus_frozen": 0, "exchange": 0, "debt_amount": 0, "note": r["comment"] or "", "pays": pays, "units": r["units"],
             "status": "ok" if typ == "SALE" else "return" if typ == "RETURN" else "exchange", "order_type": typ,
             "time": (r["date"] or "")[11:16] or "00:00", "date": (r["date"] or "")[8:10] + "." + (r["date"] or "")[5:7] + "." + (r["date"] or "")[:4]}
        if q and q not in f"{d['id']} {d['client_name']} {d['seller']} {d['cashier']}".lower():
            continue
        out.append(d)
    return out


def client_card(bot_id=None, store_id=None) -> dict:
    """Полная карточка клиента для руководителя: профиль, статистика BILLZ, заметки, долги, история покупок."""
    import erp
    with core.db() as c:
        bot = c.execute("SELECT * FROM clients WHERE user_id=?", (int(bot_id),)).fetchone() if bot_id else None
        store = c.execute("SELECT * FROM billz_clients WHERE id=?", (str(store_id),)).fetchone() if store_id else None
        phone = (bot["phone"] if bot else None) or (store["phone"] if store else None) or ""
        tail = _tail(phone)
        if not bot and tail:
            bot = c.execute("SELECT * FROM clients WHERE phone LIKE ?", ("%" + tail,)).fetchone()
        billz_id = (bot["billz_id"] if bot else None) or (store["id"] if store else None)
        if not billz_id and tail:
            r = c.execute("SELECT id FROM billz_clients WHERE phone_tail=?", (tail,)).fetchone()
            billz_id = r["id"] if r else None
        if not store and billz_id:
            store = c.execute("SELECT * FROM billz_clients WHERE id=?", (billz_id,)).fetchone()
        sc = by_phone(c, tail) if tail else None
        stier = c.execute("SELECT tier FROM store_tiers WHERE billz_id=?", (billz_id,)).fetchone() if billz_id else None
        sales = [dict(r) for r in c.execute("SELECT * FROM billz_sales WHERE customer_id=? ORDER BY date DESC LIMIT 200",
                                            (billz_id,))] if billz_id else []
        erp_sales = [dict(r) for r in c.execute("SELECT * FROM shop_sales WHERE client_id=? ORDER BY id DESC LIMIT 100",
                                                (sc["id"],))] if sc else []
    if not billz_id and tail and erp.enabled():  # нет связи — найдём клиента в BILLZ по номеру
        try:
            found = erp.find_client(phone)
            billz_id = found and found.get("billz_id")
            if billz_id and bot:
                core.update_client(bot["user_id"], billz_id=billz_id)
            if billz_id:
                with core.db() as c:
                    sales = [dict(r) for r in c.execute("SELECT * FROM billz_sales WHERE customer_id=? ORDER BY date DESC LIMIT 200",
                                                        (billz_id,))]
        except erp.BillzError:
            pass
    b = dict(bot) if bot else {}
    name = core.client_full_name(b) if bot else " ".join(x for x in ((store or {})["first_name"] if store else None,
                                                                         (store or {})["last_name"] if store else None) if x)
    res = {"bot_id": b.get("user_id"), "store_id": billz_id, "name": name or "Без имени", "phone": phone,
           "in_bot": bool(bot), "lang": b.get("lang") or "", "since": b.get("created_at", "")[:10] if bot else "",
           "birth": b.get("birth_date") or (store["birth_date"] if store else None),
           "tier": core.tier_of(b) if bot else ((stier["tier"] if stier else None) or "bronza"),
           "note": (sc["note"] if sc else "") or "", "erp_points": loyalty_balance(sc["id"], 1) if sc else 0,
           "card": None, "card_error": None, "debts": [], "history": core.flag_json("billz_history") or {}}
    if billz_id and erp.enabled():
        try:
            res["card"] = erp.customer_card(billz_id)
        except erp.BillzError as e:
            res["card_error"] = str(e)[:150]
        res["debts"] = erp._debt_items(billz_id) or []
    icons = {(r["title"] or "").lower(): r["icon"] for r in pay_types()}
    res["purchases"] = [{"date": (s["date"] or "")[:16], "shop": s["shop_name"] or "", "type": s["order_type"], "total": s["total"],
                         "units": s["units"], "seller": s["sellers"] or "", "receipt": s["external_id"] or "",
                         "pays": [{"name": p["name"], "icon": icons.get((p["name"] or "").lower(), "💳"), "sum": p["sum"]}
                                  for p in json.loads(s["payments"] or "[]")]} for s in sales]
    res["erp_sales"] = [{"id": s["id"], "date": s["created_at"][:16], "amount": s["amount"] - (s["discount"] or 0),
                         "status": s["status"]} for s in erp_sales]
    return res


def save_note(phone: str, note: str, name: str = ""):
    if len(_tail(phone)) < 9:
        return False, "У клиента нет номера — заметку некуда сохранить."
    with core.db() as c:
        cid = _client_id(c, phone, name)
        c.execute("UPDATE shop_clients SET note=? WHERE id=?", (str(note or "").strip()[:1000], cid))
    return True, "📝 Заметка сохранена"


def summary(rows: list) -> dict:
    """Итоги за период. Продажи магазина и продавцов — только полученные деньги: продажа без части «в долг»
    + погашения долгов в день погашения. Часть «в долг» — отдельно (debt_new), к продажам не прибавляется."""
    ok = [r for r in rows if r["status"] == "ok"]
    act = [r for r in rows if r["status"] in ("ok", "repay")]
    net = lambda r: r["net"] if "net" in r else sale_net(r)
    by_pay = {}
    for r in act:
        for p in r["pays"]:
            if p.get("kind") == "debt":  # «в долг» — не деньги, они придут погашением
                continue
            by_pay[p["icon"] + " " + p["title"]] = by_pay.get(p["icon"] + " " + p["title"], 0) + p["amount"]
    by_point, by_seller, by_hour, by_day = {}, {}, [0] * 24, {}
    by_hour_n, by_day_n = [0] * 24, {}  # количество чеков (продажи от 0.5) — для плиток главной
    for r in act:
        v = net(r)
        if abs(v) < 0.005:
            continue
        by_point[r["point"] or "—"] = by_point.get(r["point"] or "—", 0) + v
        by_seller[r["seller"]] = by_seller.get(r["seller"], 0) + v
        by_hour[int(r["time"][:2])] += v
        by_day[r["date"]] = by_day.get(r["date"], 0) + v  # «ДД.ММ.ГГГГ» → сумма за день (для графика за период)
        if v >= 0.5:
            by_hour_n[int(r["time"][:2])] += 1
            by_day_n[r["date"]] = by_day_n.get(r["date"], 0) + 1
    tot = sum(net(r) for r in act)
    n = sum(1 for r in act if net(r) >= 0.5)
    by_day = sorted(by_day.items(), key=lambda x: x[0][6:] + x[0][3:5] + x[0][:2])
    repays = [r for r in rows if r["status"] == "repay"]
    tx = {"sale": len(ok), "return": sum(1 for r in rows if r["status"] == "return"), "repay": len(repays),
          "exchange": sum(1 for r in rows if r["status"] == "exchange" or (r["status"] == "ok" and r.get("exchange")))}
    return {"by_day": by_day, "by_day_n": [by_day_n.get(d, 0) for d, _v in by_day], "by_hour_n": by_hour_n, "tx": tx, "tx_total": len(rows), "count": n, "total": tot, "avg": tot / n if n else 0,
            "discount": sum(r["discount"] or 0 for r in ok),
            "by_point": sorted(by_point.items(), key=lambda x: -x[1]), "by_seller": sorted(by_seller.items(), key=lambda x: -x[1]),
            "by_hour": by_hour, "amount": sum(r["amount"] for r in ok), "revenue": sum(r["revenue"] for r in ok),
            "points_spent": sum(r["points_spent"] for r in ok), "loyalty": sum(r["loyalty_amount"] for r in ok),
            "bonus": sum(r["bonus_amount"] for r in ok), "by_pay": by_pay,
            "debt_new": sum(r.get("debt_amount") or 0 for r in ok), "repaid": sum(r["amount"] for r in repays),
            "gross": sum(r["amount"] - (r["discount"] or 0) for r in ok), "sales_n": len(ok)}


# ---------- отложенные продажи ----------

def save_draft(uid: int, data: dict, draft_id=None):
    if not can(uid, "sell"):
        return False, "Нет права вводить продажи.", None
    data = {k: v for k, v in (data or {}).items() if k != "draft_id"}
    title = (str(data.get("name") or data.get("phone") or "Без клиента")[:40] + " · " +
             f"{_num(data.get('amount')):,.0f}".replace(",", " "))
    with core.db() as c:
        if draft_id:
            c.execute("UPDATE shop_drafts SET data=?, title=? WHERE id=? AND cashier_id=?",
                      (json.dumps(data, ensure_ascii=False), title, int(draft_id), uid))
            did = int(draft_id)
        else:
            did = c.execute("INSERT INTO shop_drafts(cashier_id, data, title, created_at, company_id) VALUES(?, ?, ?, ?, ?)",
                            (uid, json.dumps(data, ensure_ascii=False), title, core.now().strftime(core.FMT), company())).lastrowid
    return True, "⏸ Продажа отложена", did


def drafts(uid: int) -> list:
    me = staff_row(uid)
    with core.db() as c:
        rows = c.execute("SELECT * FROM shop_drafts WHERE company_id=?" + ("" if me.get("role") == "owner" else " AND cashier_id=?") +
                         " ORDER BY id DESC", (company(),) if me.get("role") == "owner" else (company(), uid)).fetchall()
    return [{"id": r["id"], "title": r["title"], "data": json.loads(r["data"]), "cashier": core.name(r["cashier_id"]),
             "when": r["created_at"][8:10] + "." + r["created_at"][5:7] + " " + r["created_at"][11:16]} for r in rows]


def delete_draft(uid: int, did: int):
    me = staff_row(uid)
    with core.db() as c:
        cur = c.execute("DELETE FROM shop_drafts WHERE id=?" + ("" if me.get("role") == "owner" else " AND cashier_id=?"),
                        (did,) if me.get("role") == "owner" else (did, uid))
    return (True, "Отложенная продажа удалена") if cur.rowcount else (False, "Не найдено")


# ---------- точки и типы оплаты из BILLZ ----------

def import_from_billz():
    """Загрузить магазины и типы оплаты из BILLZ (новые добавляются, существующие — по id/названию — обновляются)."""
    import erp
    if not erp.enabled():
        return False, "BILLZ не подключён."
    try:
        shops = (erp._api("GET", "/v1/shop", params={"page": 1, "limit": 100}) or {}).get("shops") or []
        ptypes = (erp._api("GET", "/v1/company/payment_type", params={"page": 1, "limit": 1000}) or {}).get("company_payment_types") or []
    except erp.BillzError as e:
        return False, f"Не удалось загрузить из BILLZ: {e}"
    np = nt = 0
    with core.db() as c:
        for s in shops:
            if s.get("deleted_at") or not s.get("name"):
                continue
            r = c.execute("SELECT id FROM shop_points WHERE billz_id=?", (s["id"],)).fetchone() or next(
                (x for x in c.execute("SELECT id, title FROM shop_points WHERE billz_id IS NULL AND company_id=?", (billz_company(),)).fetchall()
                 if (x["title"] or "").strip().lower() == s["name"].strip().lower()), None)
            if r:
                c.execute("UPDATE shop_points SET title=?, billz_id=?, address=COALESCE(NULLIF(?, ''), address) WHERE id=?",
                          (s["name"], s["id"], s.get("address") or "", r["id"]))
            else:
                c.execute("INSERT INTO shop_points(title, address, billz_id, company_id) VALUES(?, ?, ?, ?)",
                          (s["name"], s.get("address") or "", s["id"], billz_company()))
                np += 1
        # «Основной магазин» по умолчанию больше не нужен, если пришли настоящие и по нему нет продаж
        if shops:
            c.execute("UPDATE shop_points SET active=0 WHERE billz_id IS NULL AND company_id=? AND title='Основной магазин' AND "
                      "id NOT IN (SELECT DISTINCT point_id FROM shop_sales WHERE point_id IS NOT NULL)", (billz_company(),))
        for t in sorted(ptypes, key=lambda x: x.get("sequence_number") or 0):
            if t.get("dont_show_in_make_payment") or not t.get("name"):
                continue
            name, low = t["name"], t["name"].lower()
            kind = "nasiya" if re.search(NASIYA_RE, low) else \
                "debt" if re.search(r"долг|qarz|debt", low) else "normal"
            icon = "💵" if t.get("is_cash_payment_type") or "налич" in low or "naqd" in low else "🟣" if kind == "nasiya" else \
                "📝" if kind == "debt" else "💳"
            # сравнение названий — в Python: LOWER() в SQLite не понимает кириллицу
            r = c.execute("SELECT id FROM shop_pay_types WHERE billz_id=?", (t["id"],)).fetchone() or next(
                (x for x in c.execute("SELECT id, title FROM shop_pay_types WHERE billz_id IS NULL").fetchall()
                 if (x["title"] or "").strip().lower() == low.strip()), None)
            seq = int(t.get("sequence_number") or 0)
            if r:
                c.execute("UPDATE shop_pay_types SET title=?, billz_id=?, sort=?, active=1 WHERE id=?", (name, t["id"], seq, r["id"]))
            else:
                c.execute("INSERT INTO shop_pay_types(title, icon, kind, sort, billz_id) VALUES(?, ?, ?, ?, ?)",
                          (name, icon, kind, seq, t["id"]))
                nt += 1
        if ptypes:  # свои типы «по умолчанию», которых нет в BILLZ и по которым не было оплат, — выключаем и ставим в конец
            c.execute("UPDATE shop_pay_types SET active=0 WHERE billz_id IS NULL AND "
                      "id NOT IN (SELECT DISTINCT pay_type_id FROM shop_sale_pay)")
            c.execute("UPDATE shop_pay_types SET sort=1000+id WHERE billz_id IS NULL")
    return True, f"Из BILLZ: точек {len(shops)} (новых {np}), типов оплаты {len(ptypes)} (новых {nt})"


# ---------- бонусы: разморозка ----------

def bonuses_due(limit: int = 100) -> list:
    """Замороженные бонусы, у которых наступил срок (владелец подтверждает разморозку)."""
    with core.db() as c:
        return [dict(r) for r in c.execute(
            "SELECT b.*, sc.name, sc.phone FROM shop_bonus b LEFT JOIN shop_clients sc ON sc.id=b.client_id "
            "WHERE b.status='frozen' ORDER BY b.unfreeze_at LIMIT ?", (limit,))]


def unfreeze(uid: int, bonus_id: int):
    if not (can(uid, "unfreeze") or can(uid, "bonus_edit")):  # владелец или кому он дал доступ
        return False, "Размораживать бонусы может только владелец."
    with core.db() as c:
        b = c.execute("SELECT * FROM shop_bonus WHERE id=? AND status='frozen'", (bonus_id,)).fetchone()
        if not b:
            return False, "Бонус уже разморожен или не найден."
        now = core.now().strftime(core.FMT)
        if (b["unfreeze_at"] or "") > now:  # размораживает владелец вручную и только после 210 дней
            u = b["unfreeze_at"]
            return False, f"Срок ещё не наступил: разморозить можно с {u[8:10]}.{u[5:7]}.{u[:4]} (210 дней от продажи)."
        c.execute("UPDATE shop_bonus SET status='released', released_at=?, released_by=? WHERE id=?", (now, uid, bonus_id))
        if b["sale_id"]:  # «Бонус получен» у договора — ставится сам
            c.execute("UPDATE shop_sales SET bonus_got=1 WHERE id=?", (b["sale_id"],))
        c.execute("INSERT INTO shop_loyalty(client_id, amount, kind, sale_id, note, created_at, company_id) VALUES(?, ?, 'release', ?, ?, ?, ?)",
                  (b["client_id"], b["amount"], b["sale_id"], f"бонус #{bonus_id}", now, b["company_id"] or 1))
        bot_uid = c.execute("SELECT bot_uid FROM shop_clients WHERE id=?", (b["client_id"],)).fetchone()["bot_uid"]
    if settings()["client_live"] and bot_uid and (b["company_id"] or 1) == 1:  # XUPING Bonus — только бонусы XUPING
        cl = core.get_client(bot_uid) or {}
        lang = i18n.lang_of(cl.get("lang"))
        with core.db() as c:
            c.execute("INSERT INTO outbox(chat_id, text, via) VALUES(?, ?, 'client')", (bot_uid, i18n.t(
                lang, "erp_released", sum=_money(b["amount"], lang), bal=_money(loyalty_balance(b["client_id"], b["company_id"] or 1), lang))))
    try:  # тестовый бот «XUPING Bonus TEST»
        import erp_testbot
        erp_testbot.notify_release(b["client_id"], b["amount"], b["sale_id"])
    except Exception:  # noqa: BLE001
        logging.exception("ERP тест-бот: разморозка")
    return True, f"🔓 Бонус {b['amount']:,.0f} разморожен — переведён в баллы".replace(",", " ")


# ---------- ежедневно: напоминания о разморозке и сгорание баллов ----------

def auto_unfreeze() -> list:
    """Наступил срок (210 дней) — замороженный бонус сам переходит в баллы клиента, клиенту приходит сообщение."""
    now = core.now().strftime(core.FMT)
    with core.db() as c:
        due = [dict(r) for r in c.execute("SELECT b.*, sc.name, sc.phone FROM shop_bonus b LEFT JOIN shop_clients sc ON sc.id=b.client_id "
                                          "WHERE b.status='frozen' AND b.unfreeze_at<=?", (now,))]
    owner = (config.ADMINS or [0])[0]
    done = [r for r in due if unfreeze(owner, r["id"])[0]]
    if done:
        lines = [f"• {r['name'] or r['phone']}: {r['amount']:,.0f} (продажа №{r['sale_id']})".replace(",", " ") for r in done[:30]]
        with core.db() as c:
            core.notify_admins(c, "🔓 Замороженные бонусы разморожены автоматически (7 месяцев прошло):\n" + "\n".join(lines))
    return done


def _fix_freeze_dates() -> None:
    """Один раз: срок у уже замороженных бонусов — 210 дней от покупки (было 6 месяцев)."""
    if not core.flag_once("shop_freeze_210"):
        return
    with core.db() as c:
        for b in c.execute("SELECT b.id, s.created_at FROM shop_bonus b JOIN shop_sales s ON s.id=b.sale_id WHERE b.status='frozen'").fetchall():
            t = datetime.strptime(b["created_at"][:19], core.FMT) + timedelta(days=FREEZE_DAYS)
            c.execute("UPDATE shop_bonus SET unfreeze_at=? WHERE id=?", (t.strftime(core.FMT), b["id"]))
        for t in c.execute("SELECT id, title FROM shop_pay_types WHERE kind='normal'").fetchall():
            if re.search(NASIYA_RE, (t["title"] or "").lower()):
                c.execute("UPDATE shop_pay_types SET kind='nasiya' WHERE id=?", (t["id"],))


def fill_managers() -> None:
    """Один раз: у клиентов без менеджера — продавец их первой покупки."""
    if not core.flag_once("shop_fill_managers"):
        return
    with core.db() as c:
        c.execute("UPDATE shop_clients SET manager_id=(SELECT seller_id FROM shop_sales s WHERE s.client_id=shop_clients.id "
                  "AND s.status='ok' AND s.seller_id IS NOT NULL ORDER BY s.id LIMIT 1) WHERE manager_id IS NULL")


def mark_nasiya_kinds() -> None:
    """Типы оплат рассрочки (Uzum Nasiya, Iman, Variant, Anor Bank) — вид «❄︎ Рассрочка» по названию (один раз на версию правила)."""
    if not core.flag_once("shop_nasiya_kinds_2"):
        return
    with core.db() as c:
        for t in c.execute("SELECT id, title FROM shop_pay_types WHERE kind='normal'").fetchall():
            if re.search(NASIYA_RE, (t["title"] or "").lower()):
                c.execute("UPDATE shop_pay_types SET kind='nasiya' WHERE id=?", (t["id"],))


def freeze_reminders() -> None:
    """Срок замороженного бонуса наступил — напомнить владельцу (размораживает он вручную в карточке клиента)."""
    t = core.now().strftime(core.FMT)
    with core.db() as c:
        due = c.execute("SELECT b.*, sc.name, sc.phone, COALESCE(NULLIF(b.contract, ''), s.contract) AS contract FROM shop_bonus b LEFT JOIN shop_clients sc ON sc.id=b.client_id "
                        "LEFT JOIN shop_sales s ON s.id=b.sale_id WHERE b.status='frozen' AND b.reminded=0 AND b.unfreeze_at<=?", (t,)).fetchall()
        if due:
            lines = [(f"• {r['name'] or r['phone']}: {r['amount']:,.0f}" + (f" · договор {r['contract']}" if r["contract"] else "")
                      + f" (продажа №{r['sale_id']})").replace(",", " ") for r in due[:30]]
            core.notify_admins(c, "🔓 Срок замороженных бонусов наступил (210 дней). Разморозить — RADI ERP → Клиенты → карточка "
                                  "клиента → «❄︎ Замороженные бонусы»:\n" + "\n".join(lines))
            c.execute("UPDATE shop_bonus SET reminded=1 WHERE status='frozen' AND reminded=0 AND unfreeze_at<=?", (t,))


def daily() -> None:
    try:  # XUPING: раз в день — «Повышение до Silver» тем, кто набрал минимум (продажи, перенесённые / исправленные не кассой)
        if core.now().hour >= 9 and core.flag_once(f"silver_auto:{core.now():%Y-%m-%d}"):
            import erp_clients
            erp_clients.silver_auto()
    except Exception:  # noqa: BLE001
        logging.exception("XUPING: авто Silver раз в день")
    try:
        import billz_import
        import erp as _erp
        if not _erp.off():  # связь с BILLZ отключена — не ходим
            billz_import.debt_sync_tick()  # погашения долгов, сделанные в BILLZ → в ERP (раз в 30 мин, в фоне)
    except Exception:  # noqa: BLE001
        logging.exception("ERP: погашения из BILLZ")
    try:
        _fix_freeze_dates()
        mark_nasiya_kinds()
        fill_managers()
        freeze_reminders()  # авторазморозка (auto_unfreeze) пока выключена — владелец размораживает вручную
    except Exception:  # noqa: BLE001
        logging.exception("ERP: замороженные бонусы")
    try:
        import exchanges
        exchanges.plus_sync_all()  # вышел из Plus — неиспользованные обмены Plus отменяются
        exchanges.reminders()  # срок обменов по договору (30 дней) — напомнить клиенту за 3 дня
    except Exception:  # noqa: BLE001
        logging.exception("ERP: напоминания об обменах")
    try:
        import erp_clients
        erp_clients.debt_reminders()
    except Exception:  # noqa: BLE001
        logging.exception("ERP: напоминания о долгах")
    try:
        import erp_clients
        erp_clients.apply_pending_tiers()  # статус из ERP — клиенту, который только что пришёл в бот
    except Exception:  # noqa: BLE001
        logging.exception("ERP: статусы клиентов")
    try:
        import catalog
        import erp as _erp
        if not _erp.off():
            catalog.sync_due()  # каталог BILLZ: докачать после перезапуска / раз в час — изменённые товары
    except Exception:  # noqa: BLE001
        import logging
        logging.exception("Каталог BILLZ")
    t = core.now()
    if not core.flag_once(f"shop_daily:{t:%Y-%m-%d}"):
        return
    days = settings()["loyalty_expire_days"]
    if days:
        edge = (t - timedelta(days=days)).strftime(core.FMT)
        with core.db() as c:
            for r in c.execute("SELECT client_id, COALESCE(company_id, 1) AS co, SUM(amount) AS bal FROM shop_loyalty "
                               "GROUP BY 1, 2 HAVING bal>0").fetchall():  # у каждой компании свои баллы и свои покупки
                last = c.execute("SELECT MAX(created_at) FROM shop_sales WHERE client_id=? AND COALESCE(company_id, 1)=? AND status='ok'",
                                 (r["client_id"], r["co"])).fetchone()[0]
                if last and last < edge:
                    c.execute("INSERT INTO shop_loyalty(client_id, amount, kind, note, created_at, company_id) VALUES(?, ?, 'expire', ?, ?, ?)",
                              (r["client_id"], -r["bal"], f"нет покупок {days} дн.", t.strftime(core.FMT), r["co"]))


def client_wallet_for_bot(uid: int):
    """Баллы и замороженный бонус клиента бота (для кабинета), если ERP — основной."""
    if not settings()["client_live"]:
        return None
    with core.db() as c:
        cl = c.execute("SELECT phone FROM clients WHERE user_id=?", (uid,)).fetchone()
        r = c.execute("SELECT id FROM shop_clients WHERE bot_uid=? OR (phone LIKE ? AND ?<>'')",
                      (uid, "%" + _tail(cl["phone"] if cl else ""), _tail(cl["phone"] if cl else ""))).fetchone()
    if not r:
        return {"points": 0, "frozen": 0, "frozen_until": None}
    fb = frozen_bonuses(r["id"], 1)  # XUPING Bonus — баллы компании XUPING
    return {"points": loyalty_balance(r["id"], 1), "frozen": sum(b["amount"] for b in fb),
            "frozen_until": fb[0]["unfreeze_at"][:10] if fb else None}
