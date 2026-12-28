"""Общая логика: база данных, приход/уход, часы, задачи, уведомления.
Этот файл используют и бот, и мини-апп."""
import json
import logging
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import config
import staff_text as st

_DATA_DIR = getattr(config, "DATA_DIR", os.path.dirname(os.path.abspath(__file__)))
os.makedirs(_DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(_DATA_DIR, "staff.db")
FMT = "%Y-%m-%d %H:%M:%S"
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


# ---------- вспомогательное ----------

def now() -> datetime:
    return datetime.now(ZoneInfo(config.TIMEZONE)).replace(tzinfo=None, microsecond=0)


def parse(s: str) -> datetime:
    return datetime.strptime(s, FMT)


def at(day, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime(day.year, day.month, day.day, h, m)


def fmt_min(minutes: int, lang: str = None) -> str:
    return st.fmt_min(minutes, lang)


# ---------- язык сотрудника (uz / ru) ----------

def staff_lang(uid: int) -> str:
    """Язык интерфейса сотрудника. Пока не выбран — русский."""
    try:
        with db() as c:
            r = c.execute("SELECT lang FROM staff_lang WHERE user_id=?", (uid,)).fetchone()
    except sqlite3.Error:
        r = None
    return st.lang_of(r[0] if r else None)


def staff_lang_chosen(uid: int) -> bool:
    with db() as c:
        return bool(c.execute("SELECT 1 FROM staff_lang WHERE user_id=?", (uid,)).fetchone())


def set_staff_lang(uid: int, lang: str) -> str:
    lang = st.lang_of(lang)
    with db() as c:
        c.execute("INSERT OR REPLACE INTO staff_lang(user_id, lang) VALUES(?, ?)", (uid, lang))
    return lang


SHIFTS = getattr(config, "SHIFTS", {})
OFF = "off"  # выходной
_cache = {"t": 0.0, "shift": {}, "week": {}, "role": {}}


def _overrides() -> dict:
    """Графики, выбранные руководителем в кабинете (хранятся в базе)."""
    import time
    if time.time() - _cache["t"] > 30:
        try:
            with db() as c:
                _cache["shift"] = {r[0]: r[1] for r in c.execute("SELECT user_id, shift FROM emp_shift")}
                week = {}
                for uid, wd, key in c.execute("SELECT user_id, weekday, shift FROM emp_week"):
                    week.setdefault(uid, {})[wd] = key
                _cache["week"] = week
                c.execute("CREATE TABLE IF NOT EXISTS emp_role(user_id INTEGER PRIMARY KEY, role TEXT)")
                _cache["role"] = {r[0]: r[1] for r in c.execute("SELECT user_id, role FROM emp_role")}
        except sqlite3.Error:
            pass
        _cache["t"] = time.time()
    return _cache


def employee(uid: int):
    base = config.EMPLOYEES.get(uid)
    if not base:
        return None
    e = dict(base)
    e["id"] = uid
    shift = _overrides()["shift"].get(uid) or e.get("shift")
    e["shift"] = shift if shift in SHIFTS else None
    e["role"] = _overrides()["role"].get(uid) or e.get("role") or "Менеджер по продажам"  # должность из кабинета
    return e


ROLE_CHOICES = ["Менеджер по продажам", "Старший менеджер", "Лидер менеджер", "Упаковщик", "Блогер", "Фотограф"]
OLD_ROLES = {"Сотрудник", "Менеджер", "Продавец", "Кассир", "Админ"}  # всё это — «Менеджер по продажам»


def migrate_roles() -> None:
    """Один раз: «Сотрудник» / «Менеджер» → «Менеджер по продажам»; новый список должностей (с блогером)."""
    if not flag_once("roles_v3"):
        return
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS emp_role(user_id INTEGER PRIMARY KEY, role TEXT)")
        c.execute("UPDATE emp_role SET role='Менеджер по продажам' WHERE role IN ('Сотрудник', 'Менеджер', 'Продавец', 'Кассир', 'Админ')")
    custom = [r for r in (flag_json("role_choices") or []) if r not in ROLE_CHOICES and r not in OLD_ROLES]
    flag_json("role_choices", ROLE_CHOICES + custom)
    _cache["t"] = 0


def role_choices() -> list:
    """Список должностей: стандартные + добавленные руководителем + те, что уже у кого-то стоят."""
    out = list(flag_json("role_choices") or ROLE_CHOICES)
    for uid in config.EMPLOYEES:
        r = (employee(uid) or {}).get("role")
        if r and r not in out:
            out.append(r)
    return out


def edit_roles(add: str = "", remove: str = ""):
    """Добавить новую должность в список или убрать (у сотрудников она не меняется)."""
    lst = list(flag_json("role_choices") or ROLE_CHOICES)
    add = " ".join(str(add or "").split())[:40]
    if add:
        if add in lst:
            return False, "Такая должность уже есть."
        lst.append(add)
        flag_json("role_choices", lst)
        return True, f"➕ Должность добавлена: {add}"
    if remove in lst:
        if any((employee(u) or {}).get("role") == remove for u in config.EMPLOYEES):
            return False, "Эта должность стоит у сотрудников — сначала смените им должность."
        lst.remove(remove)
        flag_json("role_choices", lst)
        return True, f"Убрано: {remove}"
    return False, "Нечего менять."


def set_role(uid: int, role: str):
    """Должность сотрудника (руководитель меняет в карточке сотрудника)."""
    role = " ".join(str(role or "").split())[:40]
    if not employee(uid):
        return False, "Сотрудник не найден."
    if not role:
        return False, "Введите должность."
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS emp_role(user_id INTEGER PRIMARY KEY, role TEXT)")
        c.execute("INSERT OR REPLACE INTO emp_role(user_id, role) VALUES(?, ?)", (uid, role))
    _cache["role"][uid] = role
    lst = list(flag_json("role_choices") or ROLE_CHOICES)
    if role not in lst:  # своя должность — сразу в список для других сотрудников
        flag_json("role_choices", lst + [role])
    return True, f"💼 {name(uid)}: {role}"


def week_plan(emp) -> dict:
    """{0: '9-18', 1: '9-18', ..., 6: 'off'} — график на каждый день недели."""
    custom = _overrides()["week"].get(emp["id"], {})
    days = emp.get("days", range(7))
    base = emp.get("shift") or "custom"
    return {d: custom.get(d, base if d in days else OFF) for d in range(7)}


def day_shift(emp, day):
    """График на конкретный день: dict со start/end/title или None (выходной)."""
    key = week_plan(emp)[day.weekday()]
    if key == OFF:
        return None
    if key in SHIFTS:
        return SHIFTS[key]
    # старый формат: start/end прямо у сотрудника
    if emp.get("start") and emp.get("end"):
        return {"title": f"{emp['start']}–{emp['end']}", "short": f"{emp['start']}–{emp['end']}",
                "start": emp["start"], "end": emp["end"]}
    return {"title": "Свободный график", "short": "своб.", "start": None, "end": None}


def shift_start(emp, day) -> str:
    return day_shift(emp, day)["start"]


def shift_end(emp, day) -> str:
    return day_shift(emp, day)["end"]


def workday(emp, day) -> bool:
    """Рабочий день с точным временем. Выходной или свободный график — без окон и штрафов."""
    sh = day_shift(emp, day)
    return bool(sh and sh.get("start") and sh.get("end"))


def is_free_day(emp, day) -> bool:
    sh = day_shift(emp, day)
    return bool(sh) and not (sh.get("start") and sh.get("end"))


def has_schedule(emp, day=None) -> bool:
    return workday(emp, day or now())


def shift_title(sh, lang=None) -> str:
    """Название графика на языке сотрудника (русский — как в config.py)."""
    if sh is None:
        return st.s(lang, "day_off")
    if st.lang_of(lang) == "ru":
        return sh["title"]
    if not (sh.get("start") and sh.get("end")):
        return st.s(lang, "free_schedule")
    return st.s(lang, "range", a=sh["start"], b=sh["end"])


def shift_short(sh, lang=None) -> str:
    if sh is None:
        return "—"
    if not (sh.get("start") and sh.get("end")):
        return st.s(lang, "free_short") if st.lang_of(lang) != "ru" else sh.get("short", "своб.")
    return sh.get("short") or f"{sh['start']}–{sh['end']}"


def schedule_text(emp, day=None, lang=None) -> str:
    return shift_title(day_shift(emp, day or now()), lang)


def week_list(emp, lang=None) -> list:
    """Для кабинета: [{'day': 'Пн', 'key': '9-18', 'short': '9–18'}, ...]"""
    out = []
    for d, key in week_plan(emp).items():
        if key == OFF:
            short = "—"
        elif key in SHIFTS:
            short = shift_short(SHIFTS[key], lang)
        else:
            short = shift_short(day_shift(emp, now() + timedelta(days=(d - now().weekday()) % 7)), lang)
        out.append({"day": st.WEEKDAYS[st.lang_of(lang)][d], "key": key, "short": short})
    return out


def set_week(uid: int, plan: dict):
    """Руководитель задаёт график на каждый день недели."""
    if not config.EMPLOYEES.get(uid):
        return False, "Сотрудник не найден."
    clean = {}
    for d in range(7):
        key = str(plan.get(str(d), plan.get(d, "")))
        if key != OFF and key not in SHIFTS:
            return False, f"Не выбран график на {WEEKDAYS[d]}."
        clean[d] = key
    with db() as c:
        c.execute("DELETE FROM emp_week WHERE user_id=?", (uid,))
        c.executemany("INSERT INTO emp_week(user_id, weekday, shift) VALUES(?, ?, ?)",
                      [(uid, d, k) for d, k in clean.items()])
        L = staff_lang(uid)
        lines = [f"{st.WEEKDAYS[L][d]} — {shift_title(None if k == OFF else SHIFTS[k], L)}" for d, k in clean.items()]
        notify(c, uid, st.s(L, "week_updated") + "\n" + "\n".join(lines))
    _cache["week"][uid] = clean
    return True, f"График сохранён: {name(uid)}"


def set_shift(uid: int, shift: str):
    """Один график на все рабочие дни (старый способ)."""
    if shift not in SHIFTS:
        return False, "Такого графика нет."
    emp = employee(uid)
    if not emp:
        return False, "Сотрудник не найден."
    plan = {d: (shift if k != OFF else OFF) for d, k in week_plan(emp).items()}
    return set_week(uid, plan)


def is_admin(uid: int) -> bool:
    return uid in config.ADMINS


def name(uid: int) -> str:
    e = config.EMPLOYEES.get(uid)
    if e:
        return e["name"]
    admins = getattr(config, "ADMIN_NAMES", {})
    if uid in admins:
        return admins[uid]
    return "Руководитель" if uid in config.ADMINS else str(uid)


WINDOW = getattr(config, "WINDOW_MINUTES", 15)


def window(emp, kind: str, day):
    """Окно, когда можно отметить приход (kind="in") или уход ("out")."""
    base = at(day, shift_start(emp, day) if kind == "in" else shift_end(emp, day))
    return base - timedelta(minutes=WINDOW), base + timedelta(minutes=WINDOW)


def window_text(emp, kind: str, day, lang=None) -> str:
    if not workday(emp, day):
        return st.s(lang, "any_time")
    a, b = window(emp, kind, day)
    return f"{a:%H:%M}–{b:%H:%M}"


def in_window(emp, kind: str, t: datetime) -> bool:
    if not workday(emp, t):
        return True  # в выходной — без ограничений
    a, b = window(emp, kind, t)
    if kind == "out":
        return a <= t  # уйти можно с начала окна (задержаться — можно)
    # прийти можно с начала окна и до конца смены: опоздавший тоже отмечается (опоздание записывается,
    # штраф за неотметку в окне остаётся), раньше окна — нельзя
    return a <= t < at(t, shift_end(emp, t))


_wal = {"on": False}


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    if not _wal["on"]:  # WAL: кабинет, боты и фоновые задачи читают и пишут одновременно, не дожидаясь друг друга
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            _wal["on"] = True
        except sqlite3.Error:
            pass
    conn.execute("PRAGMA synchronous=NORMAL")  # безопасно с WAL и намного быстрее записи
    conn.execute("PRAGMA busy_timeout=15000")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# ---------- смена Telegram ID сотрудника ----------
# config.EMPLOYEES и списки руководителей — в памяти; при смене ID переименовываем их в процессе
# и помним в флаге «emp_ids» (исходный ID из config → текущий). При старте — снова, от исходных значений.
import copy as _copy

_CFG_SNAP = {k: _copy.deepcopy(v) for k, v in vars(config).items()
             if k.isupper() and isinstance(v, (list, set, tuple, dict))}  # до любых переименований
_ID_SKIP_TOKENS = {"amount", "sum", "price", "total", "qty", "count", "hours", "h", "min", "pct", "lat", "lon",
                   "acc", "bonus", "money", "cost", "debt", "days", "num", "value", "late", "early", "wd"}


def _remap_config(m: dict) -> None:
    """m: {исходный ID из config: текущий ID}. Меняет config на месте (модули держат ссылки на те же объекты)."""
    f = lambda x: m.get(x, x) if isinstance(x, int) and not isinstance(x, bool) else x
    for k, orig in _CFG_SNAP.items():
        cur = getattr(config, k)
        if isinstance(orig, dict):
            items = [(f(kk), copy_val) for kk, copy_val in orig.items()]
            cur.clear()
            cur.update(items)
        elif isinstance(cur, list):
            cur[:] = [f(x) for x in orig]
        elif isinstance(cur, set):
            cur.clear()
            cur.update(f(x) for x in orig)
        elif isinstance(cur, tuple):
            setattr(config, k, tuple(f(x) for x in orig))
    _cache["t"] = 0.0  # графики / должности из базы — перечитать


def _emp_ids_map() -> dict:
    return {int(k): int(v) for k, v in (flag_json("emp_ids") or {}).items()}


def _apply_emp_ids() -> None:
    try:
        _remap_config(_emp_ids_map())
    except Exception:  # noqa: BLE001
        logging.exception("Не удалось применить новые Telegram ID сотрудников")


def _tgid_problem(old: int, new: int):
    """Текст ошибки или None, если смена возможна (без изменений базы)."""
    if not employee(old):
        return "Сотрудник не найден."
    if not isinstance(new, int) or not (100000 <= new <= 9999999999999):
        return "Telegram ID — число из 6–13 цифр. Попросите сотрудника написать боту-справочнику, он покажет свой ID."
    if new == old:
        return "Это уже его ID."
    if new in config.EMPLOYEES:
        return f"Этот ID уже у сотрудника: {config.EMPLOYEES[new]['name']}."
    if new in config.ADMINS:
        return "Этот ID — руководитель. Сотрудника на него переводить нельзя."
    return None


def check_emp_tgid(old: int, new: int) -> tuple:
    msg = _tgid_problem(old, new)
    return (False, msg) if msg else (True, f"ID {new} свободен. Можно менять.")


def _id_columns(conn) -> list:
    out = []
    for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
        for r in conn.execute(f'PRAGMA table_info("{t}")').fetchall():
            col, ty = r[1], (r[2] or "").upper()
            if ty not in ("INTEGER", "TEXT", "") or col == "id" or set(col.lower().split("_")) & _ID_SKIP_TOKENS:
                continue
            out.append((t, col, ty))
    return out


def change_emp_tgid(old: int, new: int) -> tuple:
    """Переносит все данные сотрудника на новый Telegram ID (одной транзакцией). Перед этим — копия базы."""
    msg = _tgid_problem(old, new)
    if msg:
        return False, msg
    try:
        backup = make_backup()
    except Exception:  # noqa: BLE001
        logging.exception("Копия перед сменой ID")
        return False, "Не удалось сделать копию базы — ID не менял. Попробуйте позже."
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        for t, col, ty in _id_columns(conn):
            val = str(old) if ty == "TEXT" else old
            new_val = str(new) if ty == "TEXT" else new
            conn.execute(f'UPDATE "{t}" SET "{col}"=? WHERE "{col}"=?', (new_val, val))
        for name, value in conn.execute("SELECT name, value FROM flags WHERE name<>'emp_ids'").fetchall():
            nv = re.sub(rf"(?<!\d){old}(?!\d)", str(new), value or "")
            if nv != value:
                conn.execute("UPDATE flags SET value=? WHERE name=?", (nv, name))
        conn.execute("COMMIT")
    except sqlite3.IntegrityError as e:
        conn.execute("ROLLBACK")
        table = str(e).replace("UNIQUE constraint failed: ", "").split(".")[0]
        return False, f"Нельзя: у нового ID уже есть запись ({table}). Ничего не изменено."
    except sqlite3.Error as e:
        conn.execute("ROLLBACK")
        logging.exception("Смена ID сотрудника")
        return False, f"Ошибка базы, ничего не изменено: {e}"
    finally:
        conn.close()
    name_ = config.EMPLOYEES[old]["name"]
    m = _emp_ids_map()
    cfg = next((k for k, v in m.items() if v == old), old)  # исходный ID из config
    if new == cfg:
        m.pop(cfg, None)
    else:
        m[cfg] = new
    flag_json("emp_ids", {str(k): v for k, v in m.items()})
    _remap_config(m)
    with db() as c:
        notify(c, new, "🔐 Ваш вход в RADI Team обновлён: теперь вы входите с этого Telegram-аккаунта.\n"
                       "Все ваши данные — часы, задачи, штрафы, KPI — сохранены.\n\n"
                       "🔐 RADI Team’dagi kirishingiz yangilandi: endi shu Telegram hisobi orqali kirasiz.\n"
                       "Barcha ma’lumotlaringiz saqlandi.")
        notify_admins(c, f"🆔 {name_}: Telegram ID изменён {old} → {new}. Копия базы до смены: {os.path.basename(backup)}")
    return True, f"🆔 {name_}: ID изменён на {new}. Все данные перенесены."


def make_backup() -> str:
    """Согласованная копия базы (sqlite backup API, без остановки бота), сжатая в zip. Возвращает путь к файлу."""
    import zipfile
    stamp = now().strftime("%Y-%m-%d_%H-%M")
    raw = os.path.join(_DATA_DIR, f"backup_{stamp}.db")
    src = sqlite3.connect(DB_PATH, timeout=30)
    dst = sqlite3.connect(raw)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    out = os.path.join(_DATA_DIR, f"radi_backup_{stamp}.zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(raw, "staff.db")
    os.remove(raw)
    return out


def init_db():
    with db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions(
                id INTEGER PRIMARY KEY, user_id INTEGER, check_in TEXT, check_out TEXT,
                late_min INTEGER DEFAULT 0, early_min INTEGER DEFAULT 0, auto_closed INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS tasks(
                id INTEGER PRIMARY KEY, user_id INTEGER, title TEXT, created_at TEXT, done_at TEXT);
            CREATE TABLE IF NOT EXISTS penalties(
                id INTEGER PRIMARY KEY, user_id INTEGER, day TEXT, reason TEXT, amount TEXT,
                UNIQUE(user_id, day, reason));
            CREATE TABLE IF NOT EXISTS relay_posts(
                id INTEGER PRIMARY KEY, day TEXT, created_at TEXT, items INTEGER);
            CREATE TABLE IF NOT EXISTS flags(name TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS emp_shift(user_id INTEGER PRIMARY KEY, shift TEXT);
            CREATE TABLE IF NOT EXISTS emp_week(user_id INTEGER, weekday INTEGER, shift TEXT,
                PRIMARY KEY(user_id, weekday));
            CREATE TABLE IF NOT EXISTS proof_pending(
                user_id INTEGER PRIMARY KEY, pressed_at TEXT, expires_at TEXT);
            CREATE TABLE IF NOT EXISTS proof_used(
                file_unique_id TEXT PRIMARY KEY, user_id INTEGER, used_at TEXT);
            CREATE TABLE IF NOT EXISTS clients(
                user_id INTEGER PRIMARY KEY, phone TEXT, first_name TEXT, username TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS client_imports(
                id INTEGER PRIMARY KEY, at TEXT, filename TEXT, by_uid INTEGER, total INTEGER,
                added INTEGER, updated INTEGER, existing INTEGER, bad INTEGER, undone_at TEXT, note TEXT);
            CREATE TABLE IF NOT EXISTS rest_marks(
                id INTEGER PRIMARY KEY, user_id INTEGER, day TEXT, created_at TEXT, amount INTEGER, earning_id INTEGER);
            CREATE TABLE IF NOT EXISTS stat_topics(user_id INTEGER PRIMARY KEY, thread_id INTEGER);
            CREATE TABLE IF NOT EXISTS client_import_rows(
                import_id INTEGER, user_id INTEGER, action TEXT, old_phone TEXT,
                PRIMARY KEY(import_id, user_id));
            CREATE TABLE IF NOT EXISTS news(
                id INTEGER PRIMARY KEY, text TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS outbox(
                id INTEGER PRIMARY KEY, chat_id INTEGER, text TEXT, sent INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS investments(
                id INTEGER PRIMARY KEY, user_id INTEGER, amount INTEGER, months INTEGER, rate REAL,
                status TEXT DEFAULT 'pending', created_at TEXT, start_date TEXT, end_date TEXT,
                decided_at TEXT, paid_at TEXT, paid_amount INTEGER);
            CREATE TABLE IF NOT EXISTS invest_months(
                month TEXT PRIMARY KEY, level TEXT, set_at TEXT);
            CREATE TABLE IF NOT EXISTS invest_access(
                user_id INTEGER PRIMARY KEY, status TEXT, plan_amount TEXT, note TEXT,
                created_at TEXT, decided_at TEXT);
            CREATE TABLE IF NOT EXISTS staff_lang(user_id INTEGER PRIMARY KEY, lang TEXT);
            CREATE TABLE IF NOT EXISTS earnings(
                id INTEGER PRIMARY KEY, user_id INTEGER, amount INTEGER, month TEXT, note TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS task_templates(
                id INTEGER PRIMARY KEY, user_id INTEGER, title TEXT, repeat TEXT, weekday INTEGER,
                created_at TEXT, active INTEGER DEFAULT 1);
            CREATE TABLE IF NOT EXISTS posts(
                id INTEGER PRIMARY KEY, owner_id INTEGER, text TEXT, photo TEXT, button_text TEXT,
                button_url TEXT, audience TEXT, to_news INTEGER DEFAULT 0, status TEXT, send_at TEXT,
                created_at TEXT, sent_at TEXT, total INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS billz_clients(
                id TEXT PRIMARY KEY, first_name TEXT, last_name TEXT, phone TEXT, phones TEXT, phone_tail TEXT,
                birth_date TEXT, balance REAL, last_tx TEXT, synced TEXT);
            CREATE TABLE IF NOT EXISTS bonus_grants(
                post_id INTEGER, user_id INTEGER, billz_id TEXT, amount REAL, before REAL, after REAL,
                status TEXT, at TEXT, PRIMARY KEY(post_id, user_id));
            CREATE TABLE IF NOT EXISTS store_tiers(billz_id TEXT PRIMARY KEY, tier TEXT, set_at TEXT);
            CREATE TABLE IF NOT EXISTS billz_sales(order_id TEXT PRIMARY KEY, external_id TEXT, date TEXT, shop_id TEXT,
                shop_name TEXT, customer_name TEXT, customer_id TEXT, sellers TEXT, cashier TEXT, order_type TEXT, total REAL,
                gross REAL, discount_pct REAL, units REAL, payments TEXT, comment TEXT, synced TEXT);
            CREATE TABLE IF NOT EXISTS purchase_seen(order_id TEXT PRIMARY KEY, seen_at TEXT);
            CREATE TABLE IF NOT EXISTS channel_links(
                link TEXT PRIMARY KEY, user_id INTEGER, chat_id INTEGER, created_at TEXT, expires TEXT, used_at TEXT);
            CREATE TABLE IF NOT EXISTS projects(
                id INTEGER PRIMARY KEY, owner_id INTEGER, title TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS ptasks(
                id INTEGER PRIMARY KEY, project_id INTEGER, owner_id INTEGER, title TEXT, note TEXT,
                due_date TEXT, done_at TEXT, created_at TEXT);
            """
        )
        if "status" not in {r[1] for r in c.execute("PRAGMA table_info(tasks)")}:
            c.execute("ALTER TABLE tasks ADD COLUMN status TEXT DEFAULT 'open'")
            c.execute("UPDATE tasks SET status='done' WHERE done_at IS NOT NULL")
        if "due_date" not in {r[1] for r in c.execute("PRAGMA table_info(tasks)")}:
            c.execute("ALTER TABLE tasks ADD COLUMN due_date TEXT")
        ecols = {r[1] for r in c.execute("PRAGMA table_info(earnings)")}
        for col in ("date_from", "date_to", "kind"):  # kind: '' — прибыль от продаж, 'bonus' — бонус
            if col not in ecols:
                c.execute(f"ALTER TABLE earnings ADD COLUMN {col} TEXT")
        if "self" not in {r[1] for r in c.execute("PRAGMA table_info(tasks)")}:  # задачу сотрудник поставил себе сам
            c.execute("ALTER TABLE tasks ADD COLUMN self INTEGER DEFAULT 0")
        if "template_id" not in {r[1] for r in c.execute("PRAGMA table_info(tasks)")}:
            c.execute("ALTER TABLE tasks ADD COLUMN template_id INTEGER")
        ccols = {r[1] for r in c.execute("PRAGMA table_info(clients)")}
        for col, ddl in (("tier", "TEXT DEFAULT 'bronza'"), ("lang", "TEXT"), ("last_name", "TEXT"),
                         ("birth_date", "TEXT"), ("step", "TEXT"), ("billz_id", "TEXT"), ("billz_balance", "REAL"),
                         ("billz_purchases", "REAL"), ("billz_synced", "TEXT"), ("source", "TEXT"),
                         ("billz_debt", "REAL"), ("purchases_notified", "REAL"),
                         ("debt_notified", "REAL"), ("billz_first", "TEXT"), ("billz_last", "TEXT"),
                         ("last_purchase", "TEXT"), ("visits", "INTEGER")):
            if col not in ccols:
                c.execute(f"ALTER TABLE clients ADD COLUMN {col} {ddl}")
        ocols = {r[1] for r in c.execute("PRAGMA table_info(outbox)")}
        if "markup" not in ocols:
            c.execute("ALTER TABLE outbox ADD COLUMN markup TEXT")
        if "thread_id" not in ocols:
            c.execute("ALTER TABLE outbox ADD COLUMN thread_id INTEGER")
        if "photo" not in ocols:
            c.execute("ALTER TABLE outbox ADD COLUMN photo TEXT")
        if "texts" not in {r[1] for r in c.execute("PRAGMA table_info(news)")}:
            c.execute("ALTER TABLE news ADD COLUMN texts TEXT")
        if "bonus" not in {r[1] for r in c.execute("PRAGMA table_info(posts)")}:
            c.execute("ALTER TABLE posts ADD COLUMN bonus REAL DEFAULT 0")
        if "texts" not in {r[1] for r in c.execute("PRAGMA table_info(posts)")}:
            c.execute("ALTER TABLE posts ADD COLUMN texts TEXT")
        if "mgr_btn" not in {r[1] for r in c.execute("PRAGMA table_info(posts)")}:  # кнопка «Написать менеджеру» (ERP)
            c.execute("ALTER TABLE posts ADD COLUMN mgr_btn INTEGER DEFAULT 0")
        if "post_id" not in ocols:
            c.execute("ALTER TABLE outbox ADD COLUMN post_id INTEGER")
        if "failed" not in ocols:
            c.execute("ALTER TABLE outbox ADD COLUMN failed INTEGER DEFAULT 0")
        if "via" not in ocols:  # через какого бота отправить: client / staff (пусто — определить автоматически)
            c.execute("ALTER TABLE outbox ADD COLUMN via TEXT")
        icols = {r[1] for r in c.execute("PRAGMA table_info(investments)")}
        for col in ("early_at", "early_info", "pay_method", "pay_report"):
            if col not in icols:
                c.execute(f"ALTER TABLE investments ADD COLUMN {col} TEXT")
        if "itype" not in icols:  # вид инвестиции: mudaraba (пусто) / murabaha
            c.execute("ALTER TABLE investments ADD COLUMN itype TEXT")
        if "erp_client_id" not in icols:  # клиент RADI ERP (инвестиция добавлена вручную в карточке клиента ERP)
            c.execute("ALTER TABLE investments ADD COLUMN erp_client_id INTEGER")
        for col in ("currency", "kind"):  # валюта (UZS / USD) и кто инвестор (staff / client)
            if col not in icols:
                c.execute(f"ALTER TABLE investments ADD COLUMN {col} TEXT")
        acols = {r[1] for r in c.execute("PRAGMA table_info(invest_access)")}
        if "kind" not in acols:  # список «Кому можно инвестировать»: staff / client
            c.execute("ALTER TABLE invest_access ADD COLUMN kind TEXT")
        if "added_by" not in acols:
            c.execute("ALTER TABLE invest_access ADD COLUMN added_by INTEGER")
        if "murabaha" not in acols:  # руководитель открыл человеку Рассрочку (Мурабаху)
            c.execute("ALTER TABLE invest_access ADD COLUMN murabaha INTEGER DEFAULT 0")
        # выплаты инвестору: «💸 Оплатил» (руководитель) → «✅ Получил» (инвестор); n — № выплаты Мурабахи, 0 — итоговая
        c.execute("CREATE TABLE IF NOT EXISTS invest_payouts(inv_id INTEGER, n INTEGER, amount REAL, paid_at TEXT, paid_by INTEGER, "
                  "received_at TEXT, reminded_at TEXT, note TEXT, PRIMARY KEY(inv_id, n))")
        if "code" not in {r[1] for r in c.execute("PRAGMA table_info(proof_pending)")}:
            c.execute("ALTER TABLE proof_pending ADD COLUMN code TEXT")
        cols = {r[1] for r in c.execute("PRAGMA table_info(penalties)")}
        if "note" not in cols:
            c.execute("ALTER TABLE penalties ADD COLUMN note TEXT")
        if "paid_at" not in cols:  # штраф оплачен: не активный, но остаётся в истории и в счётчиках
            c.execute("ALTER TABLE penalties ADD COLUMN paid_at TEXT")
    import shop  # таблицы ERP (учёт продаж)
    shop.init()
    import appauth  # вход в мобильное приложение
    appauth.init()
    import bizwatch  # контроль рабочих Telegram-аккаунтов (Telegram Business)
    bizwatch.init()
    import crm  # CRM-мессенджер (просмотр переписок рабочих аккаунтов)
    crm.init()
    import autoreply  # автоответы клиентам по словам (CRM → 🤖 Автоответы)
    autoreply.init()
    import msgr  # RADI Chat (приложение Telegram для рабочих аккаунтов)
    msgr.init()
    import tgnumbers  # RADI Chat: рабочие номера на сервере, вход сотрудников по ключу
    tgnumbers.init()
    split_late_penalties()
    cancel_configured_late_days()
    import kpi  # касса сотрудника и KPI
    kpi.init()
    import sellers  # связь продавцов BILLZ с сотрудниками
    sellers.init()
    import followup  # обратная связь с клиентом на следующий день после покупки
    followup.init()
    import managers
    managers.init()
    import subs  # подписка Silver / Gold через закрытые каналы
    subs.init()
    import projects as _projects  # 🔁 повторяющиеся задачи в проектах
    _projects.init()
    migrate_roles()  # должности v2
    migrate_teams()  # команды: лидер и старшие из config.TEAM_LEADS (один раз)
    adopt_legacy_imports()  # клиенты из прежних импортов — в журнал импортов (один раз)
    _drop_rest_bonuses()  # отдых — только отметка, без бонусов (однократно)
    _penalty_migrate()  # штрафы: «с пеней» / «без пени» (колонки добавляются один раз)
    _task_pen_migrate()  # штраф, привязанный к задаче (тип, сумма, выписан ли)
    _pins_migrate()  # закрепления (сотрудники, задачи, проекты) — личные для каждого руководителя
    _apply_emp_ids()  # Telegram ID сотрудников, которые меняли в кабинете
    import savdo  # продажи из чата в BILLZ
    savdo.init()
    import packing  # упаковка: выдал → сдала → проверка → оплата за штуку
    packing.init()
    with db() as c:  # темы групп (штрафы сотрудника — в тему «Штраф» его группы)
        c.execute("CREATE TABLE IF NOT EXISTS forum_topics(chat_id INTEGER, thread_id INTEGER, name TEXT, at TEXT, "
                  "PRIMARY KEY(chat_id, thread_id))")


def notify_admins(c, text: str, buttons=None):
    """buttons — [[("Текст", "callback_data"), ...], ...] — кнопки под сообщением."""
    import json
    markup = json.dumps(buttons, ensure_ascii=False) if buttons else None
    for a in config.ADMINS:
        c.execute("INSERT INTO outbox(chat_id, text, markup) VALUES(?, ?, ?)", (a, text, markup))


def notify(c, uid: int, text: str):
    c.execute("INSERT INTO outbox(chat_id, text) VALUES(?, ?)", (uid, text))


# ---------- приход / уход ----------

def _open_session(c, uid):
    return c.execute(
        "SELECT * FROM sessions WHERE user_id=? AND check_out IS NULL ORDER BY id DESC LIMIT 1", (uid,)
    ).fetchone()


def _self_emp(uid: int):
    """Сотрудник — или руководитель, который отмечает свой рабочий день (свободный график, без окон и штрафов)."""
    e = employee(uid)
    if e:
        return e
    if is_admin(uid):
        return {"id": uid, "name": name(uid), "shift": None, "days": list(range(7)), "hours_before": 0, "boss": True}
    return None


def _close_stale(c, uid):
    """Если человек забыл отметить уход в прошлый день — закрыть по графику."""
    s = _open_session(c, uid)
    if not s:
        return
    cin = parse(s["check_in"])
    emp = employee(uid)
    t = now()
    if cin.date() >= t.date():
        return  # сегодняшнюю смену не закрываем: сотрудник может задержаться
    if emp and workday(emp, cin):
        end = at(cin.date(), shift_end(emp, cin))
    else:  # свободный график: считаем максимум 8 часов, но не позже конца дня
        end = min(cin + timedelta(hours=8), at(cin.date(), "23:59"))
    if end <= cin:
        end = cin
    c.execute("UPDATE sessions SET check_out=?, auto_closed=1 WHERE id=?", (end.strftime(FMT), s["id"]))
    if not emp and is_admin(uid):
        return  # руководитель сам себе не пишет
    notify_admins(
        c,
        f"🤷 {name(uid)} не отметил(а) уход {cin:%d.%m}. Закрыто автоматически в {end:%H:%M}.",
    )


def _geo_init(c) -> None:
    c.execute("CREATE TABLE IF NOT EXISTS mark_geo(id INTEGER PRIMARY KEY, user_id INTEGER, kind TEXT, at TEXT, "
              "lat REAL, lon REAL, acc REAL, err TEXT)")


def save_geo(uid: int, kind: str, geo: dict) -> None:
    """Геолокация при нажатии «Пришёл» / «Ушёл» (кабинет получает её сам, сотрудник ничего не отправляет)."""
    geo = geo or {}
    with db() as c:
        _geo_init(c)
        try:
            lat, lon = float(geo.get("lat")), float(geo.get("lon"))
            acc = float(geo.get("acc") or 0)
            c.execute("INSERT INTO mark_geo(user_id, kind, at, lat, lon, acc) VALUES(?, ?, ?, ?, ?, ?)",
                      (uid, kind, now().strftime(FMT), lat, lon, acc))
        except (TypeError, ValueError):
            c.execute("INSERT INTO mark_geo(user_id, kind, at, err) VALUES(?, ?, ?, ?)",
                      (uid, kind, now().strftime(FMT), str(geo.get("err") or "нет данных")[:80]))


def geo_line(uid: int, kind: str, minutes: int = 30) -> str:
    """Строка для руководителя: 📍 ссылка на карту · точность · расстояние до магазина (если задан SHOP_GEO)."""
    since = (now() - timedelta(minutes=minutes)).strftime(FMT)
    with db() as c:
        _geo_init(c)
        r = c.execute("SELECT * FROM mark_geo WHERE user_id=? AND kind=? AND at>=? ORDER BY id DESC LIMIT 1",
                      (uid, kind, since)).fetchone()
    if not r:
        return "\n📍 Локация не получена (отметка не через кнопку в кабинете)"
    if r["lat"] is None:
        return f"\n📍 Локация не получена ({r['err']})"
    line = f"\n📍 https://maps.google.com/?q={r['lat']:.6f},{r['lon']:.6f}" + (f" · ±{int(r['acc'])} м" if r["acc"] else "")
    shop = getattr(config, "SHOP_GEO", None) or [tuple(x) for x in (flag_json("shop_geo") or [])]  # [(lat, lon, «название»)]
    if shop:
        import math
        def dist(a, b):
            rad = math.radians
            dlat, dlon = rad(b[0] - a[0]), rad(b[1] - a[1])
            h = math.sin(dlat / 2) ** 2 + math.cos(rad(a[0])) * math.cos(rad(b[0])) * math.sin(dlon / 2) ** 2
            return 6371000 * 2 * math.asin(math.sqrt(h))
        d, name = min((dist((r["lat"], r["lon"]), (s[0], s[1])), s[2] if len(s) > 2 else "магазин") for s in shop)
        line += f" · {'✅ в магазине' if d <= getattr(config, 'SHOP_GEO_RADIUS', 150) else f'⚠️ {int(d)} м от магазина'} ({name})"
    return line


def check_in(uid: int, t: datetime = None, dry_run: bool = False, notify_boss: bool = True):
    """Отметить приход. dry_run — только проверить, можно ли.
    t — время прихода (например, время нажатия кнопки, если ждали кружок)."""
    emp = _self_emp(uid)
    L = staff_lang(uid)
    if not emp:
        return False, st.s(L, "not_staff")
    t = t or now()
    with db() as c:
        _close_stale(c, uid)
        s = _open_session(c, uid)
        if s:
            return False, st.s(L, "already_in", t=s['check_in'][11:16])
        if c.execute("SELECT 1 FROM sessions WHERE user_id=? AND substr(check_in, 1, 10) = ?",
                     (uid, t.strftime("%Y-%m-%d"))).fetchone() and workday(emp, t):
            return False, st.s(L, "shift_done")
        if not in_window(emp, "in", t):
            a, b = window(emp, "in", t)
            if t > b and not dry_run:
                notify_admins(c, f"⛔ {emp['name']} пытался(ась) отметить приход в {t:%H:%M} — окно закрыто ({a:%H:%M}–{b:%H:%M})")
            return False, st.s(L, "in_window_only", a=f"{a:%H:%M}", b=f"{b:%H:%M}", t=f"{t:%H:%M}")
        if dry_run:
            return True, ""
        late = 0
        if workday(emp, t):
            diff = int((t - at(t, shift_start(emp, t))).total_seconds() // 60)
            if diff > config.GRACE_MINUTES:
                late = diff
        c.execute("INSERT INTO sessions(user_id, check_in, late_min) VALUES(?, ?, ?)", (uid, t.strftime(FMT), late))
        if workday(emp, t) and not emp.get("boss"):  # штраф по часам от начала смены (до конца окна — без штрафа)
            _late_fine(c, uid, int((t - at(t, shift_start(emp, t))).total_seconds() // 60), t, shift_start(emp, t), True)
        if not notify_boss or emp.get("boss"):
            pass
        elif late:
            notify_admins(c, f"⚠️ {emp['name']} пришёл(ла) в {t:%H:%M} — опоздание {fmt_min(late)} (по графику {shift_start(emp, t)})"
                          + geo_line(uid, "in"))
        else:
            notify_admins(c, f"✅ {emp['name']} пришёл(ла) в {t:%H:%M}" + geo_line(uid, "in"))
    msg = st.s(L, "in_ok", t=f"{t:%H:%M}")
    with db() as c:
        today_tasks = _unfinished(c, uid)
    if today_tasks:
        msg += st.s(L, "tasks_today", n=len(today_tasks), btn=st.s(L, "btn_tasks"))
    if late:
        msg += st.s(L, "late", m=fmt_min(late, L))
    elif workday(emp, t):
        msg += st.s(L, "on_time")
    return True, msg


def admin_checkout(uid: int, hhmm: str = ""):
    """Руководитель сам закрывает смену сотрудника, который забыл нажать «Ушёл».
    hhmm — время ухода сегодня (по умолчанию — сейчас). Задачи не проверяем, штраф за ранний уход не ставим."""
    emp = employee(uid)
    if not emp:
        return False, "Сотрудник не найден."
    t = now()
    with db() as c:
        s = _open_session(c, uid)
        if not s:
            return False, f"{emp['name']} сейчас не на месте — закрывать нечего."
        cin = parse(s["check_in"])
        if hhmm:
            try:
                h, m = map(int, hhmm.split(":"))
                out = cin.replace(hour=h, minute=m, second=0)
            except (ValueError, TypeError):
                return False, "Время в формате ЧЧ:ММ, например 18:00."
            if out < cin:
                return False, f"Время ухода раньше прихода ({cin:%H:%M})."
            if out > t:
                return False, "Время ухода ещё не наступило."
        else:
            out = t
        c.execute("UPDATE sessions SET check_out=?, auto_closed=2 WHERE id=?", (out.strftime(FMT), s["id"]))
        worked = int((out - cin).total_seconds() // 60)
        L = staff_lang(uid)
        notify(c, uid, st.s(L, "out_by_boss", t=f"{out:%H:%M}", w=fmt_min(worked, L)))
    return True, f"🚪 Смена {emp['name']} закрыта в {out:%H:%M} · отработано {fmt_min(worked)}"


# ---------- авто-закрытие смены и часы за период ----------
# Правило: {"mode": "time", "value": "18:00"} — закрыть в это время (по дате прихода)
#          {"mode": "hours", "value": 10}     — закрыть через N часов после прихода
#          {"mode": "off"}                    — не закрывать автоматически
# Флаг «autoclose»: {"default": правило|None, "emp": {uid: правило}}; у сотрудника своё правило главнее общего.

AUTOCLOSE_FLAG = "autoclose"
AUTOCLOSE_HOURS_MAX = 16


def _ac_rules():
    v = flag_json(AUTOCLOSE_FLAG) or {}
    return v.get("default"), (v.get("emp") or {})


def _ac_pick(default, emps, uid: int):
    rule = emps[str(uid)] if str(uid) in emps else default
    return None if not rule or rule.get("mode") == "off" else rule


def autoclose_rule(uid: int):
    """Действующее правило для сотрудника (None — не закрывать автоматически)."""
    return _ac_pick(*_ac_rules(), uid)


def autoclose_text(rule) -> str:
    if not rule or rule.get("mode") == "off":
        return "выключено"
    if rule["mode"] == "hours":
        return f"через {rule['value']} ч после прихода"
    return f"в {rule['value']}"


def autoclose_view(uid: int) -> dict:
    default, emps = _ac_rules()
    own = emps.get(str(uid)) or {"mode": "inherit"}
    return {"own": own.get("mode", "inherit"), "own_value": own.get("value", ""),
            "eff": autoclose_text(_ac_pick(default, emps, uid)), "default": autoclose_text(default)}


def set_autoclose(uid: int, mode: str, value: str = "") -> tuple:
    """uid 0 — общее правило для всех; иначе — правило сотрудника (mode «inherit» — вернуть общее)."""
    mode, value = (mode or "").strip(), (value or "").strip()
    if mode not in ("inherit", "off", "time", "hours"):
        return False, "Неизвестный режим авто-закрытия."
    if uid == 0 and mode == "inherit":
        return False, "Для всех нужно выбрать: выключено, в точное время или через N часов."
    emp = employee(uid) if uid else None
    if uid and not emp:
        return False, "Сотрудник не найден."
    rule = None
    if mode == "time":
        try:
            h, m = map(int, value.split(":"))
            if not (0 <= h <= 23 and 0 <= m <= 59):
                raise ValueError
        except ValueError:
            return False, "Время в формате ЧЧ:ММ, например 18:00."
        rule = {"mode": "time", "value": f"{h:02d}:{m:02d}"}
    elif mode == "hours":
        try:
            n = int(value)
        except ValueError:
            n = 0
        if not 1 <= n <= AUTOCLOSE_HOURS_MAX:
            return False, f"Укажите число часов от 1 до {AUTOCLOSE_HOURS_MAX}."
        rule = {"mode": "hours", "value": n}
    elif mode == "off":
        rule = {"mode": "off"}
    v = flag_json(AUTOCLOSE_FLAG) or {}
    if uid == 0:
        v["default"] = rule
        who = "для всех (по умолчанию)"
    else:
        emps = v.setdefault("emp", {})
        if mode == "inherit":
            emps.pop(str(uid), None)
        else:
            emps[str(uid)] = rule
        who = emp["name"]
    flag_json(AUTOCLOSE_FLAG, v)
    return True, f"⏱ Авто-закрытие · {who}: {autoclose_text(rule) if rule else 'как для всех'}"


def autoclose_tick() -> int:
    """Закрывает открытые смены сотрудников, у которых наступил срок правила. Возвращает число закрытых."""
    t = now()
    default, emps = _ac_rules()
    if not default and not emps:
        return 0
    with db() as c:
        rows = c.execute("SELECT * FROM sessions WHERE check_out IS NULL").fetchall()
    todo = []
    for s in rows:
        uid = s["user_id"]
        rule = _ac_pick(default, emps, uid)
        if not rule or not employee(uid):
            continue
        cin = parse(s["check_in"])
        if rule["mode"] == "hours":
            end = cin + timedelta(hours=int(rule["value"]))
        else:
            end = at(cin.date(), rule["value"])
            if end <= cin:  # пришёл позже назначенного времени — сегодня не трогаем
                continue
        if t < end:
            continue
        todo.append((s["id"], uid, cin, end, rule))
    if not todo:
        return 0
    with db() as c:
        for sid, uid, cin, end, rule in todo:
            c.execute("UPDATE sessions SET check_out=?, auto_closed=3 WHERE id=? AND check_out IS NULL",
                      (end.strftime(FMT), sid))
            worked = int((end - cin).total_seconds() // 60)
            notify(c, uid, f"⏱ Смена закрыта автоматически в {end:%H:%M} · отработано {fmt_min(worked)}.\n"
                           "Если забыли отметить уход — это уже учтено. Вопросы — руководителю.")
            notify_admins(c, f"⏱ {name(uid)}: смена закрыта автоматически в {end:%H:%M} · {fmt_min(worked)} "
                             f"(правило: {autoclose_text(rule)})")
    return len(todo)


def hours_period(uid: int, d_from: str, d_to: str) -> dict:
    """Часы сотрудника за период (даты YYYY-MM-DD, включительно). Открытая смена считается до текущего времени."""
    try:
        a = datetime.strptime(d_from, "%Y-%m-%d").date()
        b = datetime.strptime(d_to, "%Y-%m-%d").date()
    except ValueError:
        return {"ok": False, "msg": "Выберите даты «с» и «по»."}
    if b < a:
        a, b = b, a
    t = now()
    with db() as c:
        rows = c.execute(
            "SELECT * FROM sessions WHERE user_id=? AND substr(check_in, 1, 10) >= ? AND substr(check_in, 1, 10) <= ? "
            "ORDER BY check_in", (uid, a.isoformat(), b.isoformat())).fetchall()
    total, days, out = 0.0, {}, []
    for r in rows:
        cin = parse(r["check_in"])
        end = parse(r["check_out"]) if r["check_out"] else t
        h = max(0.0, (end - cin).total_seconds()) / 3600
        total += h
        days[cin.date()] = days.get(cin.date(), 0.0) + h
        out.append({"day": f"{cin:%d.%m}", "in": f"{cin:%H:%M}", "out": f"{end:%H:%M}" if r["check_out"] else "",
                    "h": round(h, 2), "open": not r["check_out"], "auto": r["auto_closed"] or 0})
    return {"ok": True, "from": f"{a:%d.%m.%Y}", "to": f"{b:%d.%m.%Y}", "hours": round(total, 2),
            "days": len(days), "avg": round(total / len(days), 2) if days else 0.0,
            "sessions": out}


def check_out(uid: int):
    emp = _self_emp(uid)
    L = staff_lang(uid)
    if not emp:
        return False, st.s(L, "not_staff")
    t = now()
    th = stat_thread(uid)  # тема сотрудника в группе статистики — туда уходит «ушёл»
    with db() as c:
        _close_stale(c, uid)
        s = _open_session(c, uid)
        if not s:
            return False, st.s(L, "not_in_yet")
        if not in_window(emp, "out", t):
            a, b = window(emp, "out", t)
            return False, st.s(L, "out_not_before", a=f"{a:%H:%M}", t=f"{t:%H:%M}")
        left = [] if emp.get("boss") else _unfinished(c, uid)
        if left:
            lines = "\n".join(f"• {r['title']}" + (" — " + st.s(L, "task_review") if r["status"] == "review" else "")
                              for r in left)
            return False, st.s(L, "out_blocked", lines=lines)
        cin = parse(s["check_in"])
        worked = int((t - cin).total_seconds() // 60)
        early = 0
        if workday(emp, t):
            diff = int((at(t, shift_end(emp, t)) - t).total_seconds() // 60)
            if diff > 0:
                early = diff
        c.execute("UPDATE sessions SET check_out=?, early_min=? WHERE id=?", (t.strftime(FMT), early, s["id"]))
        text = f"🚪 {emp['name']} ушёл(ла) в {t:%H:%M}, отработал(а) {fmt_min(worked)}"
        if early:
            text += f"\n⚠️ Ранний уход: на {fmt_min(early)} раньше графика ({shift_end(emp, t)})"
        text += geo_line(uid, "out")
        if not emp.get("boss"):
            if STAT_CHAT_ID and th:  # в личную тему сотрудника в группе «RADI Статистика»
                c.execute("INSERT INTO outbox(chat_id, text, thread_id) VALUES(?, ?, ?)", (STAT_CHAT_ID, text, th))
            else:  # темы ещё нет — как раньше, руководителю
                notify_admins(c, text)
    msg = st.s(L, "out_ok", t=f"{t:%H:%M}", w=fmt_min(worked, L))
    if early:
        msg += st.s(L, "early", m=fmt_min(early, L))
    return True, msg


# ---------- часы и история ----------

def _hours(c, uid, since: str = None) -> float:
    q = "SELECT check_in, check_out FROM sessions WHERE user_id=?"
    args = [uid]
    if since:
        q += " AND check_in >= ?"
        args.append(since)
    total = 0.0
    t = now()
    for r in c.execute(q, args):
        end = parse(r["check_out"]) if r["check_out"] else t
        total += max(0, (end - parse(r["check_in"])).total_seconds()) / 3600
    return total


def _streak(c, uid, emp) -> int:
    """Сколько рабочих дней подряд человек приходил (сегодня не обнуляет серию)."""
    days = {r[0][:10] for r in c.execute("SELECT check_in FROM sessions WHERE user_id=?", (uid,))}
    if not days:
        return 0
    d = now().date()
    if d.isoformat() not in days:
        d -= timedelta(days=1)
    count = 0
    for _ in range(3650):
        came = d.isoformat() in days
        if came:
            count += 1
        elif workday(emp, d):
            break
        d -= timedelta(days=1)
    return count


def boss_day(uid: int) -> dict:
    """Рабочий день руководителя: статус, часы за сегодня / неделю / месяц и последние смены."""
    t = now()
    with db() as c:
        _close_stale(c, uid)
        s = _open_session(c, uid)
        today = t.strftime("%Y-%m-%d")
        h_today = _hours(c, uid, today)
        h_week = _hours(c, uid, (t - timedelta(days=t.weekday())).strftime("%Y-%m-%d"))
        month = t.strftime("%Y-%m-01")
        h_month = _hours(c, uid, month)
        days_month = c.execute("SELECT COUNT(DISTINCT substr(check_in, 1, 10)) FROM sessions WHERE user_id=? AND check_in >= ?",
                               (uid, month)).fetchone()[0]
        past_days = c.execute("SELECT COUNT(DISTINCT substr(check_in, 1, 10)) FROM sessions WHERE user_id=? AND check_in >= ? "
                              "AND check_in < ?", (uid, month, today)).fetchone()[0]
        came_today = bool(c.execute("SELECT 1 FROM sessions WHERE user_id=? AND check_in >= ?", (uid, today)).fetchone())
        rows = c.execute("SELECT * FROM sessions WHERE user_id=? ORDER BY check_in DESC LIMIT 14", (uid,)).fetchall()
    hist = []
    for r in rows:
        a = parse(r["check_in"]); b = parse(r["check_out"]) if r["check_out"] else None
        hist.append({"day": f"{a:%d.%m}", "wd": a.weekday(), "in": f"{a:%H:%M}", "out": f"{b:%H:%M}" if b else "",
                     "h": round(max(0, ((b or t) - a).total_seconds()) / 3600, 2), "auto": bool(r["auto_closed"])})
    return {"on_site": bool(s), "since": s["check_in"][11:16] if s else "",
            "since_ts": int(parse(s["check_in"]).timestamp()) if s else 0,
            "today": round(h_today, 2), "week": round(h_week, 2), "month": round(h_month, 2),
            "days_month": days_month, "came_today": came_today, "history": hist,
            # среднее — по законченным дням месяца (сегодняшний ещё идёт)
            "avg": round((h_month - h_today) / past_days, 2) if past_days else round(h_today, 2)}


def profile(uid: int) -> dict:
    emp = employee(uid)
    L = staff_lang(uid)
    t = now()
    with db() as c:
        _close_stale(c, uid)
        s = _open_session(c, uid)
        today = c.execute(
            "SELECT * FROM sessions WHERE user_id=? AND substr(check_in, 1, 10) = ? ORDER BY id", (uid, t.strftime("%Y-%m-%d"))
        ).fetchall()
        month_start = t.strftime("%Y-%m-01")
        week_start = (t - timedelta(days=t.weekday())).strftime("%Y-%m-%d")
        total = _hours(c, uid) + emp.get("hours_before", 0)
        late_month = c.execute(
            "SELECT COUNT(*) FROM sessions WHERE user_id=? AND late_min>0 AND check_in >= ?", (uid, month_start)
        ).fetchone()[0]
        res = {
            "id": uid,
            "name": emp["name"],
            "streak": _streak(c, uid, emp),
            "lang": L,
            "role": st.role(emp.get("role", "Сотрудник"), L),
            "schedule": schedule_text(emp, t, L),
            "has_schedule": not is_free_day(emp, t),
            "week": week_list(emp, L),
            "today_wd": t.weekday(),
            "goal": config.GOAL_HOURS,
            "total_hours": round(total, 1),
            "today_hours": round(_hours(c, uid, t.strftime("%Y-%m-%d")), 2),
            "week_hours": round(_hours(c, uid, week_start), 1),
            "month_hours": round(_hours(c, uid, month_start), 1),
            "late_month": late_month,
            "on_site": bool(s),
            "since": s["check_in"][11:16] if s else None,
            "came_today": bool(today),
            "rests": rests_for(uid, t.strftime("%Y-%m")),
            "rest_stats": rest_stats(uid),
            "penalties_month": penalties_month(c, uid),
            "penalties": penalties_list(c, uid, L),
            "penalties_total": penalties_total(c, uid),
            "penalties_active": penalties_active(c, uid),
            "workday": workday(emp, t),
            "in_window": window_text(emp, "in", t, L),
            "out_window": window_text(emp, "out", t, L),
            "can_in": in_window(emp, "in", t) and not s and not (today and workday(emp, t)),
            "late_now": bool(workday(emp, t) and not s and not today and t > window(emp, "in", t)[1]
                             and in_window(emp, "in", t)),
            "unfinished": len(_unfinished(c, uid)),
            "tasks_done_total": c.execute("SELECT COUNT(*) FROM tasks WHERE user_id=? AND status='done'", (uid,)).fetchone()[0],
            "tasks_done_month": c.execute("SELECT COUNT(*) FROM tasks WHERE user_id=? AND status='done' AND done_at>=?",
                                          (uid, month_start)).fetchone()[0],
            "can_out": bool(s) and in_window(emp, "out", t) and not _unfinished(c, uid),
        }
    return res


def history(uid: int, limit: int = 30) -> list:
    L = staff_lang(uid)
    with db() as c:
        rows = c.execute(
            "SELECT * FROM sessions WHERE user_id=? ORDER BY check_in DESC LIMIT ?", (uid, limit)
        ).fetchall()
    out = []
    t = now()
    for r in rows:
        cin = parse(r["check_in"])
        cout = parse(r["check_out"]) if r["check_out"] else None
        out.append({
            "date": f"{cin:%d.%m.%Y}",
            "wd": st.WEEKDAYS[L][cin.weekday()],
            "in": f"{cin:%H:%M}",
            "out": f"{cout:%H:%M}" if cout else None,
            "worked": fmt_min(((cout or t) - cin).total_seconds() // 60, L),
            "late": fmt_min(r["late_min"], L) if r["late_min"] else None,
            "early": fmt_min(r["early_min"], L) if r["early_min"] else None,
            "auto": r["auto_closed"] == 1, "by_boss": r["auto_closed"] == 2,
        })
    return out


# ---------- штрафы ----------

PENALTY_CHAT_ID = getattr(config, "PENALTY_CHAT_ID", None)
PENALTY_AMOUNT = getattr(config, "PENALTY_AMOUNT", "")
LATE_FINE_PER_HOUR = int(getattr(config, "LATE_FINE_PER_HOUR", 0) or 0)


def _money(n: int) -> str:
    return f"{n:,}".replace(",", " ") + " сум"


def late_fine_hours(diff_min: int) -> int:
    """Сколько «часов» штрафа: diff — минут от начала смены. До конца окна (9:15) — 0,
    с 9:16 — 1, с 10:00 — 2, с 11:00 — 3 и т.д."""
    if diff_min <= WINDOW:
        return 0
    return 1 + int(diff_min) // 60


def late_fine_amount(hours: int = 1) -> str:
    if not LATE_FINE_PER_HOUR:
        return PENALTY_AMOUNT
    return _money(hours * LATE_FINE_PER_HOUR)


def _late_key(n: int) -> str:
    return "late" if n == 1 else f"late{n}"


def late_fines_off(day: str) -> bool:
    """День без штрафов за опоздание: в config.NO_LATE_FINE_DAYS или отключён кнопкой руководителя."""
    if day in getattr(config, "NO_LATE_FINE_DAYS", []):
        return True
    with db() as c:
        return bool(c.execute("SELECT 1 FROM flags WHERE name=?", (f"no_late_fines:{day}",)).fetchone())


def cancel_late_fines(day: str = "") -> tuple:
    """Отменить все штрафы за опоздание за день (по умолчанию — сегодня) и не выписывать новые в этот день.
    Сотрудникам и в группы — «✅ Штраф отменён». Оплаченные не трогаем."""
    day = day or now().strftime("%Y-%m-%d")
    with db() as c:
        c.execute("INSERT OR IGNORE INTO flags(name, value) VALUES(?, ?)", (f"no_late_fines:{day}", now().strftime(FMT)))
        ids = [r["id"] for r in c.execute("SELECT id FROM penalties WHERE day=? AND reason LIKE 'late%' AND paid_at IS NULL",
                                          (day,))]
    for pid in ids:
        delete_penalty(pid)
    return True, f"Отменено штрафов за опоздание за {day[8:10]}.{day[5:7]}: {len(ids)}. Новые за этот день не выписываются."


def cancel_configured_late_days() -> None:
    """При запуске: один раз отменить штрафы за опоздание за дни из NO_LATE_FINE_DAYS."""
    for day in getattr(config, "NO_LATE_FINE_DAYS", []):
        if flag_once(f"late_cancel_done:{day}"):
            cancel_late_fines(day)


def _late_fine(c, uid: int, diff: int, t, start: str, arrived: bool) -> None:
    """Штраф за опоздание — ОТДЕЛЬНЫЙ штраф 50 000 за каждый час: с 9:16 — №1, с 10:00 — №2, с 11:00 — №3…
    Каждый можно отдельно оплатить или отменить (отменённый заново не выписывается)."""
    hours = late_fine_hours(diff)
    if not hours:
        return
    today = t.strftime("%Y-%m-%d")
    if is_rest_day(c, uid, today):
        return  # день отдыха — штрафы не выписываются
    if today in getattr(config, "NO_LATE_FINE_DAYS", []) or c.execute(
            "SELECT 1 FROM flags WHERE name=?", (f"no_late_fines:{today}",)).fetchone():
        return  # день без штрафов за опоздание
    L = staff_lang(uid)
    base = at(t, start)
    for n in range(1, hours + 1):
        key = _late_key(n)
        if c.execute("SELECT 1 FROM penalties WHERE user_id=? AND day=? AND reason=?", (uid, today, key)).fetchone():
            continue
        if c.execute("SELECT 1 FROM flags WHERE name=?", (f"pen_cancel:{uid}:{today}:{key}",)).fetchone():
            continue  # руководитель отменил этот штраф — не выписываем снова
        if n == 1:
            if arrived:
                reason = st.s("ru", "late_hours_reason", m=fmt_min(diff), t=f"{t:%H:%M}", start=start)
                reason_emp = st.s(L, "late_hours_reason", m=fmt_min(diff, L), t=f"{t:%H:%M}", start=start)
            else:
                w = f"{base + timedelta(minutes=WINDOW):%H:%M}"
                reason = st.s("ru", "late_reason", t=w, start=start)
                reason_emp = st.s(L, "late_reason", t=w, start=start)
        else:
            th = f"{base + timedelta(hours=n - 1):%H:%M}"
            reason = st.s("ru", "late_hour_reason", n=n, t=th, start=start)
            reason_emp = st.s(L, "late_hour_reason", n=n, t=th, start=start)
        amount = late_fine_amount(1)
        c.execute("INSERT OR IGNORE INTO penalties(user_id, day, reason, amount, note) VALUES(?, ?, ?, ?, ?)",
                  (uid, today, key, amount, reason))
        _announce(c, uid, "penalty", reason, amount, reason_emp=reason_emp)


def add_late_fine(uid: int, day: str, arrival: str) -> tuple:
    """Руководитель выписывает штраф за опоздание задним числом: день и время прихода.
    Считается тем же правилом, что и автоматический (50 000 за каждый час сверх окна), без дублей."""
    emp = employee(uid)
    if not emp:
        return False, "Сотрудник не найден."
    try:
        d = datetime.strptime(day, "%Y-%m-%d").date()
        arr_t = datetime.strptime(arrival, "%H:%M")
    except ValueError:
        return False, "Укажите дату и время прихода (ЧЧ:ММ)."
    if d > now().date():
        return False, "Нельзя выписать штраф на будущий день."
    if not workday(emp, d):
        return False, "В этот день у сотрудника нет смены с точным временем — штраф за опоздание не выписать."
    start_s = shift_start(emp, d)
    start = at(d, start_s)
    arr = at(d, f"{arr_t:%H:%M}")
    diff = int((arr - start).total_seconds() // 60)
    hours = late_fine_hours(diff)
    if not hours:
        return False, f"Опоздания нет: по графику с {start_s}, окно {WINDOW} мин, пришёл(ла) в {arrival}."
    L = staff_lang(uid)
    added = 0
    with db() as c:
        if is_rest_day(c, uid, day):
            return False, "В этот день у сотрудника отдых — штрафы не выписываются."
        for n in range(1, hours + 1):
            key = _late_key(n)
            if c.execute("SELECT 1 FROM penalties WHERE user_id=? AND day=? AND reason=?", (uid, day, key)).fetchone():
                continue
            if n == 1:
                reason = st.s("ru", "late_hours_reason", m=fmt_min(diff), t=arrival, start=start_s)
                reason_emp = st.s(L, "late_hours_reason", m=fmt_min(diff, L), t=arrival, start=start_s)
            else:
                th = f"{start + timedelta(hours=n - 1):%H:%M}"
                reason = st.s("ru", "late_hour_reason", n=n, t=th, start=start_s)
                reason_emp = st.s(L, "late_hour_reason", n=n, t=th, start=start_s)
            amount = late_fine_amount(1)
            c.execute("INSERT OR IGNORE INTO penalties(user_id, day, reason, amount, note) VALUES(?, ?, ?, ?, ?)",
                      (uid, day, key, amount, reason))
            _announce(c, uid, "penalty", reason, amount, reason_emp=reason_emp)
            added += 1
    if not added:
        return False, "Штрафы за это опоздание уже выписаны."
    return True, f"⏰ {emp['name']}: выписано штрафов за опоздание: {added} · {late_fine_amount(added)}"


def split_late_penalties() -> None:
    """Один раз: старые «накопленные» штраф за опоздание (напр. 150 000) — разбить на отдельные по 50 000."""
    if not LATE_FINE_PER_HOUR or not flag_once("late_split_v1"):
        return
    import re
    with db() as c:
        for r in c.execute("SELECT * FROM penalties WHERE reason='late' AND paid_at IS NULL").fetchall():
            n = int(re.sub(r"\D", "", r["amount"] or "") or 0)
            k = n // LATE_FINE_PER_HOUR
            if k <= 1 or n % LATE_FINE_PER_HOUR:
                continue
            start = "09:00"
            mm = re.search(r"график (\d\d:\d\d)", r["note"] or "")
            if mm:
                start = mm.group(1)
            first = r["note"]
            if (first or "").startswith("не отметил"):
                w = (datetime.strptime(start, "%H:%M") + timedelta(minutes=WINDOW)).strftime("%H:%M")
                first = st.s("ru", "late_reason", t=w, start=start)
            c.execute("UPDATE penalties SET amount=?, note=? WHERE id=?", (late_fine_amount(1), first, r["id"]))
            for h in range(2, k + 1):
                th = (datetime.strptime(start, "%H:%M") + timedelta(hours=h - 1)).strftime("%H:%M")
                c.execute("INSERT OR IGNORE INTO penalties(user_id, day, reason, amount, note) VALUES(?, ?, ?, ?, ?)",
                          (r["user_id"], r["day"], _late_key(h), late_fine_amount(1),
                           st.s("ru", "late_hour_reason", n=h, t=th, start=start)))


# ---------- заработок сотрудников (пока вводит руководитель вручную) ----------

MONTHS_RU = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь",
             "ноябрь", "декабрь"]
MONTHS_UZ = ["yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avgust", "sentabr", "oktabr", "noyabr",
             "dekabr"]


def _month_title(ym: str, lang=None) -> str:
    y, m = map(int, ym.split("-"))
    names = MONTHS_UZ if st.lang_of(lang) == "uz" else MONTHS_RU
    return f"{names[m - 1].capitalize()} {y}"


def _sum(n) -> str:
    return f"{int(n):,}".replace(",", " ") + " сум"


MONTHS_RU_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
                 "ноября", "декабря"]


def _period_title(d1: str, d2: str, lang=None) -> str:
    """'2026-11-10','2026-11-20' → «10–20 ноября 2026» (uz: «10–20 noyabr 2026»)."""
    a, b = datetime.strptime(d1, "%Y-%m-%d"), datetime.strptime(d2, "%Y-%m-%d")
    names = MONTHS_UZ if st.lang_of(lang) == "uz" else MONTHS_RU_GEN
    if a == b:
        return f"{a.day} {names[a.month - 1]} {a.year}"
    if (a.year, a.month) == (b.year, b.month):
        return f"{a.day}–{b.day} {names[b.month - 1]} {b.year}"
    if a.year == b.year:
        return f"{a.day} {names[a.month - 1]} – {b.day} {names[b.month - 1]} {b.year}"
    return f"{a.day} {names[a.month - 1]} {a.year} – {b.day} {names[b.month - 1]} {b.year}"


def add_earning(uid: int, amount, month: str = "", note: str = "", date_from: str = "", date_to: str = "",
                kind: str = ""):
    """Заработок за период «с … по …» (date_from, date_to: YYYY-MM-DD) или, по-старому, за месяц (YYYY-MM).
    kind: '' — прибыль от продаж, 'bonus' — бонус."""
    kind = "bonus" if kind == "bonus" else ""
    if not employee(uid):
        return False, "Сотрудник не найден."
    try:
        amount = int(str(amount).replace(" ", "").replace("\u00a0", "").replace(",", "").replace(".", ""))
    except ValueError:
        return False, "Введите сумму числом."
    if amount <= 0:
        return False, "Сумма должна быть больше нуля."
    d1 = d2 = None
    if date_from or date_to:
        try:
            d1 = datetime.strptime((date_from or date_to)[:10], "%Y-%m-%d")
            d2 = datetime.strptime((date_to or date_from)[:10], "%Y-%m-%d")
        except ValueError:
            return False, "Неверная дата."
        if d1 > d2:
            return False, "Дата «с» позже даты «по»."
        month = d2.strftime("%Y-%m")
        p1, p2 = slot_range(earn_slot(uid), d1.date())
        if d2.date() > p2:
            return False, (f"Даты выходят за период сотрудника ({p1:%d.%m}–{p2:%d.%m}). "
                           "Внесите прибыль отдельно за каждый период.")
    else:
        month = (month or now().strftime("%Y-%m"))[:7]
        try:
            datetime.strptime(month, "%Y-%m")
        except ValueError:
            return False, "Неверный месяц."
    with db() as c:
        c.execute("INSERT INTO earnings(user_id, amount, month, note, created_at, date_from, date_to, kind) "
                  "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                  (uid, amount, month, (note or "").strip()[:200], now().strftime(FMT),
                   d1 and d1.strftime("%Y-%m-%d"), d2 and d2.strftime("%Y-%m-%d"), kind))
    when = _period_title(d1.strftime("%Y-%m-%d"), d2.strftime("%Y-%m-%d")) if d1 else _month_title(month)
    return True, f"{'🎁' if kind else '💵'} {name(uid)}: +{_sum(amount)} · {when}"


def is_rest_day(c, uid: int, day: str) -> bool:
    return bool(c.execute("SELECT 1 FROM rest_marks WHERE user_id=? AND day=?", (uid, day)).fetchone())


def rests_for(uid: int, month: str) -> list:
    """Отметки отдыха сотрудника за календарный месяц (YYYY-MM), новые сверху."""
    with db() as c:
        rows = c.execute("SELECT id, day, fines FROM rest_marks WHERE user_id=? AND substr(day,1,7)=? "
                         "ORDER BY day DESC, id DESC", (uid, month)).fetchall()
    return [{"id": r["id"], "day": r["day"], "fines": r["fines"] or 0} for r in rows]


def rest_stats(uid: int) -> dict:
    """Сколько отдыхов и отменённых штрафов: за этот месяц и за всё время."""
    month = now().strftime("%Y-%m")
    with db() as c:
        r = c.execute("SELECT COUNT(*) AS n, COALESCE(SUM(fines),0) AS f FROM rest_marks WHERE user_id=?", (uid,)).fetchone()
        m = c.execute("SELECT COUNT(*) AS n, COALESCE(SUM(fines),0) AS f FROM rest_marks WHERE user_id=? "
                      "AND substr(day,1,7)=?", (uid, month)).fetchone()
    return {"month_days": m["n"], "month_fines": m["f"], "total_days": r["n"], "total_fines": r["f"]}


def rest_add(uid: int, day: str):
    """Отметить отдых на день: отмечается день, а все неоплаченные штрафы за этот день отменяются
    и новые за этот день не выписываются. Бонусов нет."""
    if not employee(uid):
        return False, "Сотрудник не найден."
    try:
        d = datetime.strptime(str(day)[:10], "%Y-%m-%d").date()
    except ValueError:
        return False, "Неверная дата."
    if d > now().date():
        return False, "Нельзя отметить отдых на будущий день."
    ds = d.strftime("%Y-%m-%d")
    with db() as c:
        if is_rest_day(c, uid, ds):
            return False, "Отдых на этот день уже отмечен."
        c.execute("INSERT INTO rest_marks(user_id, day, created_at, fines) VALUES(?, ?, ?, 0)",
                  (uid, ds, now().strftime(FMT)))
        pids = [r["id"] for r in c.execute("SELECT id FROM penalties WHERE user_id=? AND day=? AND paid_at IS NULL",
                                           (uid, ds)).fetchall()]
    for pid in pids:
        delete_penalty(pid)
    with db() as c:
        c.execute("UPDATE rest_marks SET fines=? WHERE user_id=? AND day=?", (len(pids), uid, ds))
    extra = f", штрафов за этот день отменено: {len(pids)}" if pids else ""
    return True, f"🌴 {name(uid)}: отдых {d:%d.%m} отмечен{extra}"


def rest_undo(rest_id: int):
    """Снять отметку отдыха. Штрафы, отменённые отдыхом, сами не возвращаются."""
    with db() as c:
        r = c.execute("SELECT * FROM rest_marks WHERE id=?", (rest_id,)).fetchone()
        if not r:
            return False, "Отметка не найдена."
        c.execute("DELETE FROM rest_marks WHERE id=?", (rest_id,))
    return True, f"Отметка отдыха {r['day'][8:10]}.{r['day'][5:7]} снята (отменённые штрафы не возвращаются)"


def _drop_rest_bonuses() -> None:
    """Однократно: убрать бонусы, которые создавала прежняя версия отметки отдыха.
    И добавить колонку fines (сколько штрафов отменил отдых)."""
    with db() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(rest_marks)")}
        if "fines" not in cols:
            c.execute("ALTER TABLE rest_marks ADD COLUMN fines INTEGER DEFAULT 0")
        c.execute("DELETE FROM earnings WHERE id IN (SELECT earning_id FROM rest_marks WHERE earning_id IS NOT NULL)")
        c.execute("UPDATE rest_marks SET earning_id=NULL WHERE earning_id IS NOT NULL")


def delete_earning(eid: int):
    with db() as c:
        r = c.execute("SELECT * FROM earnings WHERE id=?", (eid,)).fetchone()
        if not r:
            return False, "Запись не найдена."
        c.execute("DELETE FROM earnings WHERE id=?", (eid,))
    return True, f"Запись удалена: {name(r['user_id'])}, {_sum(r['amount'])}"


# Периоды прибыли сотрудника: числа, с которых начинается каждый этап месяца. [1] — весь месяц, [11] — с 11 по 10,
# [10, 26] — 10–25 и 26–9, [1, 11, 21] — 1–10, 11–20, 21–конец. Начальные значения — config.EARN_PERIODS,
# руководитель меняет в кабинете (карточка сотрудника → 💵 Foyda), хранится в flag_json("earn_periods").


def _clean_starts(v) -> list:
    if isinstance(v, int):
        v = [v]
    if isinstance(v, str):
        v = [x for x in v.replace(";", ",").replace(" ", ",").split(",") if x]
    try:
        days = sorted({int(x) for x in (v or [])})
    except (TypeError, ValueError):
        return []
    return days if days and all(1 <= d <= 28 for d in days) and len(days) <= 6 else []


def earn_slot(uid: int) -> list:
    v = (flag_json("earn_periods") or {}).get(str(uid))
    return _clean_starts(v) or _clean_starts(getattr(config, "EARN_PERIODS", {}).get(uid)) or [1]


def slot_words(starts) -> str:
    starts = _clean_starts(starts) or [1]
    if starts == [1]:
        return "с 1 по последнее число"
    parts = []
    for i, s in enumerate(starts):
        nxt = starts[(i + 1) % len(starts)]
        end = "конец" if nxt == 1 else str(nxt - 1)
        parts.append(f"{s}–{end}")
    return ("с " + parts[0].replace("–", " по ")) if len(parts) == 1 else ", ".join(parts)


# Режимы периодов, из которых выбирает руководитель (числа начала этапов → название)
EARN_MODES = [([1], "Месяц: 1–30/31"), ([11], "Месяц: 11–10"), ([10, 26], "2 этапа: 10–25 · 26–9"),
              ([1, 11, 21], "3 этапа: 1–10 · 11–20 · 21–31")]


def set_earn_slot(uid: int, starts):
    if not employee(uid):
        return False, "Сотрудник не найден."
    days = _clean_starts(starts)
    if not days:  # свой период: числа начала этапов 1–28, до 3 этапов
        return False, "Впишите число от 1 до 28 (с какого числа начинается период)."
    if len(days) > 3:
        return False, "Не больше 3 этапов."
    m = flag_json("earn_periods") or {}
    m[str(uid)] = days
    flag_json("earn_periods", m)
    return True, f"{name(uid)}: режим — {dict((str(k), t) for k, t in EARN_MODES).get(str(days), 'свой: ' + slot_words(days))}"


def _next_month(d):
    return d.replace(year=d.year + d.month // 12, month=d.month % 12 + 1)


def slot_range(starts, d=None):
    """Период сотрудника, в который попадает день d: (первый день, последний день)."""
    starts = _clean_starts(starts) or [1]
    d = d or now().date()
    if hasattr(d, "date"):
        d = d.date()
    before = [s for s in starts if s <= d.day]
    if before:
        d1 = d.replace(day=before[-1])
    else:
        d1 = (d.replace(day=1) - timedelta(days=1)).replace(day=starts[-1])
    later = [s for s in starts if s > d1.day]
    d2 = d1.replace(day=later[0]) if later else _next_month(d1).replace(day=starts[0])
    return d1, d2 - timedelta(days=1)


def slot_title(starts, d1, lang=None) -> str:
    starts = _clean_starts(starts) or [1]
    if starts == [1]:
        return _month_title(d1.strftime("%Y-%m"), lang)
    d1, d2 = slot_range(starts, d1)
    return _period_title(d1.strftime("%Y-%m-%d"), d2.strftime("%Y-%m-%d"), lang)


def _row_day(r) -> str:
    """День, по которому запись попадает в период: конец её периода (старые записи «за месяц» — конец месяца)."""
    if r["date_to"]:
        return r["date_to"]
    first = datetime.strptime(r["month"] + "-01", "%Y-%m-%d").date()
    return (_next_month(first) - timedelta(days=1)).strftime("%Y-%m-%d")


def _row_range(r) -> tuple:
    """Даты записи (с, по) строками; старые записи «за месяц» — весь месяц."""
    if r["date_from"]:
        return r["date_from"], r["date_to"] or r["date_from"]
    first = datetime.strptime(r["month"] + "-01", "%Y-%m-%d").date()
    return first.strftime("%Y-%m-%d"), (_next_month(first) - timedelta(days=1)).strftime("%Y-%m-%d")


def _in_slot(r, start: list):
    """Начало периода сотрудника, в который запись входит ЦЕЛИКОМ (или None, если она выходит за его границы)."""
    a, b = _row_range(r)
    d1, d2 = slot_range(start, datetime.strptime(a, "%Y-%m-%d").date())
    return d1 if b <= d2.strftime("%Y-%m-%d") else None


def _is_bonus(r) -> bool:
    if r["kind"]:
        return r["kind"] == "bonus"
    n = (r["note"] or "").strip().lower()  # старые записи: по комментарию «Bonus» / «Premiya»
    return n.startswith(("bonus", "premiya", "бонус", "премия"))


def _by_slot(rows, start: int, lang=None) -> list:
    """Итоги по периодам сотрудника (новые сверху): общий заработок = прибыль от продаж + бонусы этого периода.
    В период входят только записи, которые ЦЕЛИКОМ внутри него (записи, выходящие за границы, — никуда)."""
    slots = {}
    for r in rows:
        d1 = _in_slot(r, start)
        if not d1:
            continue
        k = d1.strftime("%Y-%m-%d")
        m = slots.setdefault(k, {"month": k, "title": slot_title(start, d1, lang), "amount": 0, "sales": 0, "bonus": 0,
                                 "parts": []})
        bonus = _is_bonus(r)
        m["amount"] += r["amount"]
        m["bonus" if bonus else "sales"] += r["amount"]
        m["parts"].append({"id": r["id"], "amount": r["amount"], "note": r["note"] or "", "bonus": bonus,
                           "day": _row_day(r),
                           "title": _period_title(r["date_from"], r["date_to"], lang) if r["date_from"]
                           else _month_title(r["month"], lang)})
    for m in slots.values():  # внутри: сначала прибыль от продаж, потом бонусы по датам
        m["parts"].sort(key=lambda p: (p["bonus"], p["day"]))
    return [slots[k] for k in sorted(slots, reverse=True)]


MON_SHORT_RU = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
MON_SHORT_UZ = ["yan", "fev", "mar", "apr", "may", "iyn", "iyl", "avg", "sen", "okt", "noy", "dek"]


def _short_period(a, b, lang=None) -> str:
    """«1–10 дек», «26 ноя – 9 дек»."""
    n = MON_SHORT_UZ if st.lang_of(lang) == "uz" else MON_SHORT_RU
    if (a.year, a.month) == (b.year, b.month):
        return f"{a.day}–{b.day} {n[b.month - 1]}"
    return f"{a.day} {n[a.month - 1]} – {b.day} {n[b.month - 1]}"


def _cycle(start: list, d, by_key: dict, lang=None) -> list:
    """Этапы месяца сотрудника, в который попадает день d (каждый — с суммами из by_key)."""
    anchor = slot_range(start, d)[0].replace(day=1)
    today = now().date()
    out = []
    for st_day in start:
        a1, a2 = slot_range(start, anchor.replace(day=st_day))
        m = by_key.get(a1.strftime("%Y-%m-%d"), {})
        out.append({"month": a1.strftime("%Y-%m-%d"), "short": _short_period(a1, a2, lang),
                    "title": slot_title(start, a1, lang), "amount": m.get("amount", 0), "sales": m.get("sales", 0),
                    "bonus": m.get("bonus", 0), "parts": m.get("parts", []),
                    "current": a1 <= today <= a2, "future": a1 > today})
    return out


def _cycle_title(start: list, cycle: list, lang=None) -> str:
    if start[0] == 1:
        return _month_title(cycle[0]["month"][:7], lang)
    end = slot_range(start, datetime.strptime(cycle[-1]["month"], "%Y-%m-%d").date())[1]
    return _period_title(cycle[0]["month"], end.strftime("%Y-%m-%d"), lang)


def earnings_of(uid: int, lang: str = None) -> dict:
    """Заработок сотрудника: всего, за этот год, за текущий период (с N по N−1) и по периодам (новые сверху)."""
    year = now().strftime("%Y")
    start = earn_slot(uid)
    with db() as c:
        rows = c.execute("SELECT * FROM earnings WHERE user_id=? "
                         "ORDER BY COALESCE(date_to, month || '-31') DESC, id DESC", (uid,)).fetchall()
    months = _by_slot(rows, start, lang)
    c1, c2 = slot_range(start)
    cur = next((m for m in months if m["month"] == c1.strftime("%Y-%m-%d")), {})
    # этапы текущего цикла (месяца сотрудника): 1 ячейка — сплошной месяц, 2 — два этапа, 3 — три
    by_key = {m["month"]: m for m in months}
    cycle = _cycle(start, c1, by_key, lang)
    prev = _cycle(start, datetime.strptime(cycle[0]["month"], "%Y-%m-%d").date() - timedelta(days=1), by_key, lang)
    outside = [{"id": r["id"], "amount": r["amount"], "note": r["note"] or "", "bonus": _is_bonus(r),
                "title": _period_title(*_row_range(r), lang)} for r in rows if not _in_slot(r, start)]
    inside = [r for r in rows if _in_slot(r, start)]
    return {"total": sum(r["amount"] for r in inside),
            "year": sum(r["amount"] for r in inside if _row_day(r).startswith(year)),
            "count": len(rows), "cycle": cycle, "outside": outside,
            "month_sum": sum(x["amount"] for x in cycle), "month_title": _cycle_title(start, cycle, lang),
            "prev_sum": sum(x["amount"] for x in prev), "prev_title": _cycle_title(start, prev, lang),
            "prev_sales": sum(x["sales"] for x in prev), "prev_bonus": sum(x["bonus"] for x in prev),
            "mode": next((t for k, t in EARN_MODES if k == start), "Свой: " + slot_words(start)),
            "last": months[0]["title"] if months else "",
            "months": months,
            "slot": start, "slot_words": slot_words(start),
            "cur": cur.get("amount", 0), "cur_sales": cur.get("sales", 0), "cur_bonus": cur.get("bonus", 0),
            "cur_title": slot_title(start, c1, lang),
            "cur_from": c1.strftime("%Y-%m-%d"), "cur_to": c2.strftime("%Y-%m-%d")}


# ---------- ежемесячный отчёт «ISH NATIJALARI» (кнопкой в кабинете: сотруднику в личку + в группу Atchet) ----------
MONTHS_UZ_GEN = ["yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avgust", "sentabr", "oktabr", "noyabr",
                 "dekabr"]


def _uzs(n) -> str:
    return f"{int(round(n)):,}".replace(",", " ") + " so‘m"


def _cycle_bounds(start: list, d):
    """Первый и последний день месяца сотрудника (всех этапов), в который попадает день d."""
    anchor = slot_range(start, d)[0].replace(day=1)
    a1 = slot_range(start, anchor.replace(day=start[0]))[0]
    a2 = slot_range(start, anchor.replace(day=start[-1]))[1]
    return a1, a2


def _period_sums(uid: int, a, b, start: list) -> dict:
    """Прибыль от продаж и бонусы за месяц сотрудника [a, b] (записи — по дате окончания, как в Foyda)."""
    with db() as c:
        rows = c.execute("SELECT * FROM earnings WHERE user_id=?", (uid,)).fetchall()
        days = c.execute("SELECT COUNT(DISTINCT substr(check_in, 1, 10)) FROM sessions WHERE user_id=? "
                         "AND substr(check_in, 1, 10) BETWEEN ? AND ?",
                         (uid, a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d"))).fetchone()[0]
    sales = bonus = 0
    for r in rows:
        f, t = _row_range(r)
        if a.strftime("%Y-%m-%d") <= f and t <= b.strftime("%Y-%m-%d"):  # только целиком внутри периода
            if _is_bonus(r):
                bonus += r["amount"]
            else:
                sales += r["amount"]
    return {"from": a, "to": b, "sales": sales, "bonus": bonus, "total": sales + bonus, "days": days}


def _report_periods(uid: int, n: int = 8) -> list:
    """Закончившиеся периоды для отчёта (новые сверху): каждый этап, а у 2- и 3-этапных ещё и весь месяц.
    У сплошного месяца (1–30/31, 11–10) этап и месяц совпадают — один отчёт."""
    start = earn_slot(uid)
    today = now().date()
    out, d = [], slot_range(start, today)[0] - timedelta(days=1)  # последний день прошлого этапа
    while len(out) < n:
        a, b = slot_range(start, d)
        if len(start) > 1:
            ca, cb = _cycle_bounds(start, a)
            if cb == b:  # этап закрывает месяц — сначала отчёт за весь месяц
                out.append({"key": f"m:{ca:%Y-%m-%d}", "kind": "m", "from": ca, "to": cb})
            out.append({"key": f"s:{a:%Y-%m-%d}", "kind": "s", "from": a, "to": b,
                        "stage": start.index(a.day) + 1, "stages": len(start)})
        else:
            out.append({"key": f"m:{a:%Y-%m-%d}", "kind": "m", "from": a, "to": b})
        d = a - timedelta(days=1)
    return out[:n]


def _prev_period(uid: int, per: dict) -> dict:
    """Предыдущий период того же вида: для этапа — прошлый этап, для месяца — прошлый месяц."""
    start = earn_slot(uid)
    d = per["from"] - timedelta(days=1)
    if per["kind"] == "s":
        a, b = slot_range(start, d)
        return {"key": f"s:{a:%Y-%m-%d}", "from": a, "to": b}
    a, b = _cycle_bounds(start, d) if len(start) > 1 else slot_range(start, d)
    return {"key": f"m:{a:%Y-%m-%d}", "from": a, "to": b}


def _ptitle(uid: int, per: dict) -> str:
    t = _period_title(per["from"].strftime("%Y-%m-%d"), per["to"].strftime("%Y-%m-%d"))
    if per["kind"] == "s":
        return f"{per['stage']}-й этап · {t}"
    return f"Весь месяц · {t}" if len(earn_slot(uid)) > 1 else t


def _num(v) -> int:
    try:
        return int(str(v or "").replace(" ", "").replace(" ", "").replace(",", "").replace(".", "") or 0)
    except ValueError:
        return 0


# ---------- посещаемость: часы, опоздания, пропуски, отдых и оценка ----------

STAT_CHAT_ID = getattr(config, "STAT_CHAT_ID", None)  # группа «RADI Статистика» (темы по сотрудникам)
EARLY_MIN = 10  # пришёл раньше смены больше чем на столько минут — «раньше»


def stat_thread(uid: int):
    with db() as c:
        r = c.execute("SELECT thread_id FROM stat_topics WHERE user_id=?", (uid,)).fetchone()
    return r["thread_id"] if r else None


def save_stat_thread(uid: int, thread_id: int) -> None:
    with db() as c:
        c.execute("INSERT OR REPLACE INTO stat_topics(user_id, thread_id) VALUES(?, ?)", (uid, thread_id))


def stat_missing_topics() -> list:
    """Сотрудники, у которых ещё нет темы в группе статистики."""
    with db() as c:
        have = {r["user_id"] for r in c.execute("SELECT user_id FROM stat_topics")}
    return [(uid, name(uid)) for uid in config.EMPLOYEES if uid not in have]


def period_stats(uid: int, a, b) -> dict:
    """Статистика сотрудника за период [a, b] (даты, включительно):
    часы, вовремя / раньше / опоздал / не пришёл, отдыхи и оценка 1–10 (только если были рабочие дни).
    Оценка: 10 − 1 за каждое опоздание − 2 за каждый пропущенный рабочий день; отдых не снижает оценку."""
    emp = employee(uid) or {}
    t = now()
    today = t.date()
    lo, hi = a.strftime("%Y-%m-%d"), (b + timedelta(days=1)).strftime("%Y-%m-%d")
    with db() as c:
        rows = c.execute("SELECT check_in, check_out, late_min FROM sessions WHERE user_id=? AND check_in >= ? "
                         "AND check_in < ? ORDER BY check_in", (uid, lo, hi)).fetchall()
        rest_days = {r["day"] for r in c.execute("SELECT day FROM rest_marks WHERE user_id=? AND day>=? AND day<=?",
                                                 (uid, lo, b.strftime("%Y-%m-%d")))}
        first = c.execute("SELECT MIN(check_in) FROM sessions WHERE user_id=?", (uid,)).fetchone()[0]
    # пропуски считаем только с первого дня, когда сотрудник начал отмечаться (до этого учёта не было)
    since = parse(first).date() if first else None
    hours = 0.0
    first_by_day = {}
    for r in rows:
        first_by_day.setdefault(r["check_in"][:10], r)
        end = parse(r["check_out"]) if r["check_out"] else t
        hours += max(0, (end - parse(r["check_in"])).total_seconds()) / 3600
    late = early = ontime = absent = workdays = 0
    d = a
    while d <= b:
        iso = d.isoformat()
        wd = workday(emp, d)
        counted = since is not None and d >= since
        if wd and d <= today and counted:
            workdays += 1
        if wd and iso in first_by_day:
            r = first_by_day[iso]
            cin = parse(r["check_in"])
            if (r["late_min"] or 0) > 0:
                late += 1
            elif cin < at(d, shift_start(emp, d)) - timedelta(minutes=EARLY_MIN):
                early += 1
            else:
                ontime += 1
        elif wd and counted and d < today and iso not in rest_days:
            absent += 1
        d += timedelta(days=1)
    score = max(1, min(10, 10 - late - 2 * absent)) if workdays else None
    return {"from": a, "to": b, "hours": round(hours, 1), "late": late, "early": early, "ontime": ontime,
            "absent": absent, "rests": len(rest_days), "workdays": workdays, "score": score}


def score_line(uid: int, a, b) -> str:
    """Строка с оценкой для отчёта «ISH NATIJALARI» (по-узбекски, как шаблон)."""
    s = period_stats(uid, a, b)
    if s["score"] is None:
        return ""
    return (f"⭐ <b>Baho:</b> {s['score']}/10\n"
            f"⏰ Kechikish: {s['late']} · ✅ Vaqtida: {s['ontime']} · ⏩ Erta: {s['early']} · "
            f"❌ Kelmagan: {s['absent']} · 🌴 Dam olish: {s['rests']}\n"
            f"⏱ Ishlagan soat: {s['hours']}\n\n")


def stat_report_text(uid: int, title: str, a, b, monthly: bool) -> str:
    """Отчёт в тему сотрудника: часы, опоздания, вовремя / раньше, пропуски, отдыхи (и оценка — за месяц)."""
    s = period_stats(uid, a, b)
    lines = [f"📊 <b>{title}</b>", f"👤 <b>{name(uid)}</b>", "",
             f"⏱ Отработано: <b>{s['hours']} ч</b> (рабочих дней: {s['workdays']})",
             f"✅ Вовремя: {s['ontime']} · ⏩ Раньше: {s['early']}",
             f"⏰ Опоздал: {s['late']}",
             f"❌ Не пришёл: {s['absent']}",
             f"🌴 Отдыхов: {s['rests']}"]
    if monthly and s["score"] is not None:
        lines += ["", f"⭐ <b>Оценка за месяц: {s['score']} / 10</b>"]
    return "\n".join(lines)


def stat_reports_tick() -> int:
    """Отчёты в темы группы статистики: неделя — по понедельникам в 10:00, месяц с оценкой — 1-го числа в 10:00.
    Каждый отчёт сотрудника уходит один раз; если у сотрудника ещё нет темы, отчёт уйдёт, когда тема появится."""
    if not STAT_CHAT_ID:
        return 0
    t = now()
    if t.hour < 10:
        return 0
    jobs = []  # (ключ, заголовок, начало, конец, месячный)
    if t.weekday() == 0:
        mon = (t - timedelta(days=7)).date()
        sun = mon + timedelta(days=6)
        jobs.append((f"w:{mon.isoformat()}", f"Неделя {mon:%d.%m}–{sun:%d.%m.%Y}", mon, sun, False))
    if t.day == 1:
        last = (t.replace(day=1) - timedelta(days=1)).date()
        jobs.append((f"m:{last:%Y-%m}", f"Месяц {last:%m.%Y}", last.replace(day=1), last, True))
    n = 0
    for key, title, a, b, monthly in jobs:
        for uid in config.EMPLOYEES:
            th = stat_thread(uid)
            if not th or not flag_once(f"stat_rep:{uid}:{key}"):
                continue
            with db() as c:
                c.execute("INSERT INTO outbox(chat_id, text, thread_id) VALUES(?, ?, ?)",
                          (STAT_CHAT_ID, "HTML:" + stat_report_text(uid, title, a, b, monthly), th))
            n += 1
    return n


SUMMARY_HOUR = 22  # ежедневная сводка руководителю (по Ташкенту)


def day_summary_text(day) -> str:
    """Сводка за день: кто пришёл и ушёл, сколько часов. Коротко, по одной строке на сотрудника."""
    t = now()
    lo, hi = day.strftime("%Y-%m-%d"), (day + timedelta(days=1)).strftime("%Y-%m-%d")
    with db() as c:
        rows = c.execute("SELECT user_id, check_in, check_out FROM sessions WHERE check_in >= ? AND check_in < ? "
                         "ORDER BY check_in", (lo, hi)).fetchall()
    by = {}
    for r in rows:
        by.setdefault(r["user_id"], []).append(r)
    lines = [f"📋 Сводка за {day:%d.%m.%Y}"]
    for uid in config.EMPLOYEES:
        if (employee(uid) or {}).get("boss") or uid not in by:
            continue
        ss = by[uid]
        first_in = parse(ss[0]["check_in"])
        ended = [s for s in ss if s["check_out"]]
        still = len(ss) > len(ended)  # есть смена без «ушёл» — ещё на работе или не закрыта
        worked = 0
        for s in ss:
            end = parse(s["check_out"]) if s["check_out"] else t
            worked += max(0, int((end - parse(s["check_in"])).total_seconds() // 60))
        out = f"{parse(ended[-1]['check_out']):%H:%M}" if ended and not still else "ещё на смене"
        lines.append(f"• {name(uid)} — пришёл {first_in:%H:%M}, ушёл {out} · {fmt_min(worked)}")
    absent = []
    for uid in config.EMPLOYEES:
        emp = employee(uid) or {}
        if emp.get("boss") or uid in by:
            continue
        if workday(emp, day):
            absent.append(name(uid))
    lines.append("")
    lines.append("❌ Не отметились: " + (", ".join(absent) if absent else "никто"))
    if len(lines) == 3 and not by:
        lines.insert(1, "Сегодня никто не отметился.")
    return "\n".join(lines)


def day_summary_tick() -> int:
    """Раз в день в 22:00 — сводка руководителю в личку. Отправляется один раз за день."""
    t = now()
    if t.hour < SUMMARY_HOUR or not flag_once(f"day_sum:{t.date().isoformat()}"):
        return 0
    text = day_summary_text(t.date())
    with db() as c:
        notify_admins(c, text)
    return 1


def report_text(uid: int, per: dict, days: int, sales: int, bonus: int, prev_total: int, prev_days: int) -> str:
    """Текст «ISH NATIJALARI» по шаблону руководителя."""
    emp = employee(uid) or {}
    who = "Menejer" if "менеджер" in (emp.get("role") or "").lower() else "Xodim"
    first = (emp.get("name") or name(uid)).split()[0]
    dt = lambda x: f"{x.day}-{MONTHS_UZ_GEN[x.month - 1]}"
    line = "━━━━━━━━━━━━━━"
    total = sales + bonus
    avg = total / days if days else 0
    head = "🌟 <b>ISH NATIJALARI</b> 🌟"
    if per["kind"] == "s":
        head += f"\n🔖 {per['stage']}-bosqich ({per['stage']}/{per['stages']})"
    elif len(earn_slot(uid)) > 1:
        head += "\n🗓 Oylik natija (barcha bosqichlar)"
    text = (f"{head}\n\n👤 {who}: <b>{first}</b>\n📅 Davr: {dt(per['from'])} — {dt(per['to'])}\n"
            f"📆 Ish kunlari: {days} kun\n\n" + score_line(uid, per["from"], per["to"]) +
            f"💎 <b>ASOSIY DAROMAD:</b>\n{_uzs(sales)}\n\n🎁 <b>BONUS:</b>\n{_uzs(bonus)}\n\n{line}\n\n"
            f"💰 <b>JAMI DAROMAD:</b>\n\n<b>{_uzs(total)}</b>\n\n"
            f"📅 Bir kunlik o‘rtacha daromad:\n{_uzs(avg)}\n\n{line}\n\n📊 <b>TAQQOSLASH</b>\n\n")
    q_avg = prev_total / prev_days if prev_total and prev_days else 0
    if q_avg:
        diff = round(avg) - round(q_avg)
        pct = diff / q_avg * 100
        sign = "+" if diff > 0 else "−" if diff < 0 else ""
        pct_t = f"{sign}{abs(pct):.2f}".replace(".", ",") + "%"
        text += (f"🔹 O‘tgan davr: {_uzs(q_avg)}/kun\n🔹 Joriy davr: {_uzs(avg)}/kun\n\n"
                 f"{'📈' if diff > 0 else '📉' if diff < 0 else '➖'} Farq: {sign}{_uzs(abs(diff))}/kun ({pct_t})\n\n")
        if diff > 0:
            text += "🔥 Ajoyib natija! O‘tgan davrdan yuqori — shu sur’atda davom etamiz! 🚀"
        elif diff < 0:
            text += ("💪 Bu safar natija biroz pasaydi, lekin bu to‘xtash uchun sabab emas! "
                     "Keyingi davrda yanada yuqori natijaga erishamiz! 🚀")
        else:
            text += "👍 Natija barqaror! Keyingi davrda yanada yuqoriga chiqamiz! 🚀"
    else:
        text += f"🔹 Joriy davr: {_uzs(avg)}/kun\n\n🚀 Keyingi davrda yanada yuqori natijaga erishamiz!"
    return text


def _sent_rec(allv: dict, k: str) -> dict:
    v = allv.get(k) or {}
    return v if isinstance(v, dict) else {"at": v}


def report_form(uid: int, key: str = "", vals: dict = None) -> dict:
    """Форма отчёта: закончившиеся периоды, выбранный, поля (из Foyda и отметок — руководитель правит), текст."""
    pers = _report_periods(uid)
    per = next((p for p in pers if p["key"] == key), pers[0])
    sent_all = flag_json("month_reports_sent") or {}
    start = earn_slot(uid)
    s = _period_sums(uid, per["from"], per["to"], start)
    pv = _prev_period(uid, per)
    ps = _period_sums(uid, pv["from"], pv["to"], start)
    psent = _sent_rec(sent_all, f"{uid}:{pv['key']}")
    sent = _sent_rec(sent_all, f"{uid}:{per['key']}")
    stage_days = 0
    if per["kind"] == "m" and len(start) > 1:  # месяц из этапов: дни — сумма дней из отправленных отчётов этапов
        for st_day in start:
            a1 = slot_range(start, per["from"].replace(day=st_day))[0]  # per["from"] — начало месяца сотрудника
            stage_days += _num(_sent_rec(sent_all, f"{uid}:s:{a1:%Y-%m-%d}").get("days"))
    # рабочие дни по умолчанию — все дни периода (сотрудник получает за весь период); руководитель может поправить
    cal = (per["to"] - per["from"]).days + 1
    pcal = (pv["to"] - pv["from"]).days + 1
    f = {"days": sent.get("days") or stage_days or cal, "sales": sent.get("sales", s["sales"]),
         "bonus": sent.get("bonus", s["bonus"]),
         "prev_total": sent.get("prev_total", psent.get("total") or ps["total"]),
         "prev_days": sent.get("prev_days", psent.get("days") or pcal)}
    for k, v in (vals or {}).items():
        if k in f and v is not None:
            f[k] = v
    n = {k: _num(v) for k, v in f.items()}
    lst = [{"key": p["key"], "title": _ptitle(uid, p), "sent": bool(sent_all.get(f"{uid}:{p['key']}"))} for p in pers]
    return {"periods": lst, "key": per["key"], "title": _ptitle(uid, per), "fields": f,
            "prev_title": _period_title(pv["from"].strftime("%Y-%m-%d"), pv["to"].strftime("%Y-%m-%d")),
            "text": report_text(uid, per, n["days"], n["sales"], n["bonus"], n["prev_total"], n["prev_days"]),
            "sent": sent.get("at", ""), "group": bool(getattr(config, "PENALTY_CHATS", {}).get(uid))}


def send_report(uid: int, key: str, vals: dict):
    if not employee(uid):
        return False, "Сотрудник не найден."
    r = report_form(uid, key, vals)
    n = {k: _num(v) for k, v in r["fields"].items()}
    if n["days"] <= 0:
        return False, "Впишите рабочие дни (Ish kunlari)."
    if n["sales"] + n["bonus"] <= 0:
        return False, "Впишите прибыль."
    own = getattr(config, "PENALTY_CHATS", {}).get(uid)
    with db() as c:
        notify(c, uid, "HTML:" + r["text"])
        if own:
            c.execute("INSERT INTO outbox(chat_id, text) VALUES(?, ?)", (own[0], "HTML:" + r["text"]))
        notify_admins(c, "HTML:📤 <b>Отчёт отправлен</b> · " + name(uid) + "\n\n" + r["text"])
    m = flag_json("month_reports_sent") or {}
    m[f"{uid}:{r['key']}"] = dict(n, total=n["sales"] + n["bonus"], at=now().strftime("%d.%m %H:%M"))
    flag_json("month_reports_sent", m)
    return True, f"📤 Отчёт отправлен: {name(uid)} — в личку" + (" и в группу Atchet" if own else "")


def report_reminders() -> int:
    """Утром после конца этапа (и месяца) — напомнить руководителю отправить отчёты. Раз на период."""
    t = now()
    if t.hour < 10:
        return 0
    due = {}
    for uid in config.EMPLOYEES:
        for p in _report_periods(uid, 2):
            if p["to"] == t.date() - timedelta(days=1) and flag_once(f"report_remind:{uid}:{p['key']}"):
                due.setdefault(_ptitle(uid, p), []).append(name(uid))
    if due:
        with db() as c:
            notify_admins(c, "📊 Закончился период — пора отправить отчёты «ISH NATIJALARI»:\n\n" + "\n".join(
                f"• {k}: {', '.join(v)}" for k, v in due.items()) +
                "\n\nКабинет → Команда → сотрудник → 💵 Foyda → 📊 Отчёт")
    return len(due)


# ---------- команды: руководитель (CEO) распределяет сотрудников по командам лидеров ----------
# Начальные значения — config.TEAM_LEADS {сотрудник: лидер}; изменения из кабинета — flag_json("team_leads") (0 — без лидера).

def team_leads() -> dict:
    out = {int(k): int(v) for k, v in getattr(config, "TEAM_LEADS", {}).items()}
    for k, v in (flag_json("team_leads") or {}).items():
        out[int(k)] = int(v or 0)
    return {k: v for k, v in out.items() if v and k in config.EMPLOYEES and v in config.EMPLOYEES and k != v}


def _ancestors(uid: int, leads: dict) -> set:
    seen = set()
    while uid in leads and uid not in seen:
        seen.add(uid)
        uid = leads[uid]
    return seen | {uid}


def set_team(leader: int, members) -> tuple:
    """Состав команды лидера: отмеченные — к нему, снятые — без лидера."""
    if leader not in config.EMPLOYEES:
        return False, "Сотрудник не найден."
    try:
        members = {int(m) for m in (members or [])}
    except (TypeError, ValueError):
        return False, "Неверный список."
    leads = team_leads()
    up = _ancestors(leader, leads)  # нельзя взять в команду своего лидера (и выше) — будет круг
    bad = [name(m) for m in members if m in up]
    if bad:
        return False, f"Нельзя: {', '.join(bad)} — лидер(ы) выше по цепочке."
    m = flag_json("team_leads") or {}
    for uid in config.EMPLOYEES:
        if uid in members:
            m[str(uid)] = leader
        elif leads.get(uid) == leader:
            m[str(uid)] = 0
    flag_json("team_leads", m)
    return True, f"👥 Команда {name(leader)}: {len(members)} чел."


def my_team(uid: int) -> dict:
    """Лидер сотрудника и его команда (с подкомандами)."""
    leads = team_leads()
    kids = {}
    for k, v in leads.items():
        kids.setdefault(v, []).append(k)

    L = staff_lang(uid)

    def node(u, depth=0):
        e = employee(u) or {}
        sub = [node(k, depth + 1) for k in sorted(kids.get(u, []), key=name)] if depth < 3 else []
        return {"id": u, "name": name(u), "role": st.role(e.get("role", ""), L), "team": sub,
                "size": len(sub) + sum(x["size"] for x in sub)}
    lead = leads.get(uid)
    return {"lead": {"id": lead, "name": name(lead), "role": st.role((employee(lead) or {}).get("role", ""), L)}
            if lead else None, "members": node(uid)["team"]}


def migrate_teams() -> None:
    """Один раз: должности «Лидер менеджер» / «Старший менеджер» для команды из config.TEAM_LEADS."""
    if not flag_once("migrate_team_roles_2026_12"):
        return
    leads = {int(k): int(v) for k, v in getattr(config, "TEAM_LEADS", {}).items()}
    for lead in set(leads.values()):
        if lead in config.EMPLOYEES:
            set_role(lead, "Лидер менеджер")
    for m in leads:
        if m in config.EMPLOYEES:
            set_role(m, "Старший менеджер")


def earnings_team() -> list:
    """Для руководителя: итог по каждому сотруднику и записи."""
    return [dict(earnings_of(uid), id=uid, name=name(uid)) for uid in config.EMPLOYEES]


SHIFT_REMINDERS = getattr(config, "SHIFT_REMINDERS", True)


def shift_reminders() -> int:
    """Напоминания сотрудникам с графиком (не свободным): за WINDOW минут до начала смены — отметить приход
    (если ещё не отметился), за WINDOW минут до конца — отметить уход (если на месте). Каждое — раз в день."""
    if not SHIFT_REMINDERS:
        return 0
    t = now()
    today = t.strftime("%Y-%m-%d")
    sent = 0
    with db() as c:
        for uid in config.EMPLOYEES:
            emp = employee(uid)
            if not emp or not workday(emp, t):  # выходной или свободный график — без напоминаний
                continue
            L = staff_lang(uid)
            in_from, in_to = window(emp, "in", t)
            if in_from <= t < in_to:
                came = c.execute("SELECT 1 FROM sessions WHERE user_id=? AND substr(check_in, 1, 10) = ?",
                                 (uid, today)).fetchone()
                waiting = c.execute("SELECT 1 FROM proof_pending WHERE user_id=?", (uid,)).fetchone()
                if not came and not waiting and flag_once(f"remind_in:{uid}:{today}"):
                    notify(c, uid, st.s(L, "remind_in", m=WINDOW, start=shift_start(emp, t),
                                        until=f"{in_to:%H:%M}", btn=st.s(L, "btn_in")))
                    sent += 1
            out_from = window(emp, "out", t)[0]
            end = at(t, shift_end(emp, t))
            if out_from <= t < end + timedelta(minutes=WINDOW) and _open_session(c, uid) \
                    and flag_once(f"remind_out:{uid}:{today}"):
                notify(c, uid, st.s(L, "remind_out", m=WINDOW, end=shift_end(emp, t), btn=st.s(L, "btn_out")))
                sent += 1
    return sent


PENI_RATE = 0.10  # пеня: +10% от текущей суммы каждые сутки (сложный процент)


PIN_KINDS = ("emp", "task", "proj")


def _pins_migrate() -> None:
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS pins(user_id INTEGER, kind TEXT, item_id INTEGER, created_at TEXT, "
                  "PRIMARY KEY(user_id, kind, item_id))")


def pins_of(uid: int) -> dict:
    """Закреплённое у этого пользователя: {"emp": [id…], "task": [id…], "proj": [id…]} (в порядке закрепления)."""
    out = {k: [] for k in PIN_KINDS}
    with db() as c:
        for r in c.execute("SELECT kind, item_id FROM pins WHERE user_id=? ORDER BY created_at, item_id", (uid,)):
            if r["kind"] in out:
                out[r["kind"]].append(r["item_id"])
    return out


def toggle_pin(uid: int, kind: str, item_id: int) -> tuple:
    """Закрепить / открепить. Возвращает (ok, закреплено_сейчас)."""
    if kind not in PIN_KINDS:
        return False, False
    with db() as c:
        if c.execute("DELETE FROM pins WHERE user_id=? AND kind=? AND item_id=?", (uid, kind, item_id)).rowcount:
            return True, False
        c.execute("INSERT INTO pins(user_id, kind, item_id, created_at) VALUES(?, ?, ?, ?)",
                  (uid, kind, item_id, now().strftime(FMT)))
    return True, True


def _task_pen_migrate() -> None:
    with db() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
        for col, ddl in (("pen_kind", "TEXT"), ("pen_amount", "TEXT"), ("pen_done", "INTEGER DEFAULT 0")):
            if col not in cols:
                c.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
        tcols = {r[1] for r in c.execute("PRAGMA table_info(task_templates)")}
        for col, ddl in (("pen_kind", "TEXT"), ("pen_amount", "TEXT")):  # штраф за невыполнение — в шаблоне повтора
            if col not in tcols:
                c.execute(f"ALTER TABLE task_templates ADD COLUMN {col} {ddl}")


def _penalty_migrate() -> None:
    with db() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(penalties)")}
        for col, ddl in (("kind", "TEXT DEFAULT 'plain'"), ("base", "INTEGER"), ("peni_days", "INTEGER DEFAULT 0")):
            if col not in cols:
                c.execute(f"ALTER TABLE penalties ADD COLUMN {col} {ddl}")


def _digits(text) -> int:
    return int(re.sub(r"\D", "", str(text or "")) or 0)


def peni_tick() -> int:
    """Пеня по штрафам «с пеней». День 1 — со следующего дня после штрафа: если сотрудник нажал «Ушёл»
    в этот день или уже 18:00 — начисляется первый процент. Дальше — каждый день в 18:00 (сложный процент),
    пока штраф не оплачен. Сумма в колонке amount меняется, в reason ничего не пишется. Возвращает число изменений."""
    t = now()
    today = t.date()
    changed = 0
    with db() as c:
        rows = c.execute("SELECT * FROM penalties WHERE kind='peni' AND paid_at IS NULL AND base > 0").fetchall()
        for r in rows:
            start = datetime.strptime(r["day"], "%Y-%m-%d").date() + timedelta(days=1)
            if today < start:
                continue
            done = r["peni_days"] or 0
            if done == 0:
                out_today = c.execute("SELECT 1 FROM sessions WHERE user_id=? AND check_out IS NOT NULL "
                                      "AND substr(check_out,1,10)=?", (r["user_id"], today.isoformat())).fetchone()
                if not (out_today or t.hour >= 18):
                    continue
                target = 1 if today == start else (today - start).days + 1
            else:
                target = (today - start).days + (1 if t.hour >= 18 else 0)
            if target <= done:
                continue
            amount = float(r["base"])
            for _ in range(target):
                amount *= 1 + PENI_RATE
            amount = round(amount)
            c.execute("UPDATE penalties SET peni_days=?, amount=? WHERE id=?", (target, _money(amount), r["id"]))
            changed += 1
    return changed


def check_penalties():
    """Штраф тем, кто не отметил приход до конца окна (например до 09:15).
    Вызывается ботом раз в минуту."""
    try:
        peni_tick()  # пеня по штрафам «с пеней»
    except Exception:
        logging.exception("Ошибка при начислении пени")
    t = now()
    today = t.strftime("%Y-%m-%d")
    with db() as c:
        for uid in config.EMPLOYEES:
            emp = employee(uid)
            if not workday(emp, t) or t <= window(emp, "in", t)[1]:
                continue
            came = c.execute(
                "SELECT 1 FROM sessions WHERE user_id=? AND substr(check_in, 1, 10) = ?", (uid, today)
            ).fetchone()
            if came:
                continue
            if c.execute("SELECT 1 FROM proof_pending WHERE user_id=?", (uid,)).fetchone():
                continue  # нажал «Пришёл», ждём кружок — штраф пока не выписываем
            # всё ещё не пришёл: 9:16 — 50 000, 10:00 — +50 000, 11:00 — +50 000… до конца смены
            start = shift_start(emp, t)
            tt = min(t, at(t, shift_end(emp, t)))
            _late_fine(c, uid, int((tt - at(t, start)).total_seconds() // 60), tt, start, False)


def save_topic(chat_id: int, thread_id: int, name: str) -> None:
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS forum_topics(chat_id INTEGER, thread_id INTEGER, name TEXT, at TEXT, "
                  "PRIMARY KEY(chat_id, thread_id))")
        c.execute("INSERT INTO forum_topics(chat_id, thread_id, name, at) VALUES(?, ?, ?, ?) ON CONFLICT(chat_id, thread_id) "
                  "DO UPDATE SET name=excluded.name, at=excluded.at", (chat_id, thread_id, name, now().strftime(FMT)))


def is_penalty_topic(name: str) -> bool:
    n = (name or "").lower()
    title = (getattr(config, "PENALTY_CHAT_TITLE", "") or "").lower()
    return "штраф" in n or "shtraf" in n or "jarima" in n or (title and n == title)


def penalty_topic(chat_id: int):
    """ID темы «Штраф» / «Shtraf/Bonus» в группе (бот запоминает темы по сообщениям в них)."""
    with db() as c:
        rows = c.execute("SELECT thread_id, name FROM forum_topics WHERE chat_id=? ORDER BY at DESC", (chat_id,)).fetchall()
    for r in rows:
        if is_penalty_topic(r["name"]):
            return r["thread_id"]
    return None


def _announce(c, uid, title_key, reason, amount, reason_emp=None):
    """Сообщение о штрафе: в группу (или руководителям) — по-русски, самому сотруднику — на его языке."""
    text = f"{st.s('ru', title_key)}\n👤 {name(uid)}\n📅 {now():%d.%m.%Y}\nПричина: {reason}"
    if amount:
        text += f"\n💰 Сумма: {amount}"
    own = getattr(config, "PENALTY_CHATS", {}).get(uid)
    if own:  # у сотрудника своя группа: штраф — в тему «Штраф» (Shtraf/Bonus), если бот её уже знает
        c.execute("INSERT INTO outbox(chat_id, text, thread_id) VALUES(?, ?, ?)",
                  (own[0], text, own[1] or penalty_topic(own[0])))
    elif PENALTY_CHAT_ID:
        c.execute("INSERT INTO outbox(chat_id, text) VALUES(?, ?)", (PENALTY_CHAT_ID, text))
    else:
        notify_admins(c, text)
    L = staff_lang(uid)
    mine = st.s(L, "penalty_msg", title=st.s(L, title_key), date=f"{now():%d.%m.%Y}", reason=reason_emp or reason)
    if amount:
        mine += st.s(L, "penalty_sum", amount=amount)
    notify(c, uid, mine)


def add_penalty(uid: int, reason: str, amount: str = "", peni: bool = False) -> None:
    """Ручной штраф от руководителя. peni=True — «с пеней»: со следующего дня сумма растёт на 10% в сутки."""
    t = now()
    reason = reason.strip()[:300]
    amount = amount.strip()[:50]
    with db() as c:
        _insert_penalty(c, uid, reason, amount, peni)


def _insert_penalty(c, uid: int, reason: str, amount: str, peni: bool) -> None:
    """Выписать штраф в том же соединении (без вложенного db() — иначе база блокируется)."""
    t = now()
    base = _digits(amount) if peni else None
    c.execute(
        "INSERT INTO penalties(user_id, day, reason, amount, note, kind, base, peni_days) VALUES(?, ?, ?, ?, ?, ?, ?, 0)",
        (uid, t.strftime("%Y-%m-%d"), f"manual:{t.strftime(FMT)}:{os.urandom(3).hex()}", amount, reason,
         "peni" if peni else "plain", base),
    )
    _announce(c, uid, "penalty", reason, amount)


def delete_penalty(pid: int):
    with db() as c:
        r = c.execute("SELECT * FROM penalties WHERE id=?", (pid,)).fetchone()
        if not r:
            return False, "Штраф не найден."
        c.execute("DELETE FROM penalties WHERE id=?", (pid,))
        if (r["reason"] or "").startswith("late"):  # автоштраф за опоздание — не выписывать его заново
            c.execute("INSERT OR IGNORE INTO flags(name, value) VALUES(?, ?)",
                      (f"pen_cancel:{r['user_id']}:{r['day']}:{r['reason']}", now().strftime(FMT)))
        _announce(c, r["user_id"], "penalty_cancelled", r["note"] or "—", r["amount"],
                  reason_emp=_penalty_reason(r, staff_lang(r["user_id"])))
    return True, "Штраф отменён."


def pay_penalty(pid: int):
    """Штраф оплачен: перестаёт быть активным, но остаётся в истории и в счётчиках «всего» / «за месяц»."""
    with db() as c:
        r = c.execute("SELECT * FROM penalties WHERE id=?", (pid,)).fetchone()
        if not r:
            return False, "Штраф не найден."
        if r["paid_at"]:
            return False, "Штраф уже отмечен как оплаченный."
        c.execute("UPDATE penalties SET paid_at=? WHERE id=?", (now().strftime(FMT), pid))
        _announce(c, r["user_id"], "penalty_paid", r["note"] or "—", r["amount"],
                  reason_emp=_penalty_reason(r, staff_lang(r["user_id"])))
    return True, "Штраф отмечен как оплаченный ✅"


def penalties_active(c, uid) -> int:
    return c.execute("SELECT COUNT(*) FROM penalties WHERE user_id=? AND paid_at IS NULL", (uid,)).fetchone()[0]


def penalties_total(c, uid) -> int:
    return c.execute("SELECT COUNT(*) FROM penalties WHERE user_id=?", (uid,)).fetchone()[0]


def _penalty_reason(r, lang=None) -> str:
    """Причина штрафа на языке сотрудника (автоштраф за опоздание переводится, ручной — как написал руководитель)."""
    import re
    note = r["note"] or ""
    if (r["reason"] or "").startswith("late"):
        m = re.search(r"^опоздание, (\d+)-й час: приход не отмечен до (\d\d:\d\d) \(график (\d\d:\d\d)\)", note)
        if m:
            return st.s(lang, "late_hour_reason", n=m.group(1), t=m.group(2), start=m.group(3))
        m = re.search(r"до (\d\d:\d\d) \(график (\d\d:\d\d)\)", note)
        if m:
            return st.s(lang, "late_reason", t=m.group(1), start=m.group(2))
        m = re.search(r"^опоздание (.+) \(приход (\d\d:\d\d), по графику (\d\d:\d\d)\)", note)
        if m:
            return st.s(lang, "late_hours_reason", m=m.group(1), t=m.group(2), start=m.group(3))
        return note or st.s(lang, "late_short")
    return note or st.s(lang, "late_short")


def penalties_list(c, uid, lang=None, history: bool = False) -> list:
    """Активные (неоплаченные, за любое время) + оплаченные за этот месяц.
    history=True — вся история штрафов (последние 200)."""
    if history:
        rows = c.execute("SELECT * FROM penalties WHERE user_id=? ORDER BY day DESC, id DESC LIMIT 200", (uid,)).fetchall()
    else:
        rows = c.execute(
            "SELECT * FROM penalties WHERE user_id=? AND (paid_at IS NULL OR day >= ?) ORDER BY paid_at IS NOT NULL, id DESC",
            (uid, now().strftime("%Y-%m-01")),
        ).fetchall()
    return [
        {"id": r["id"], "date": datetime.strptime(r["day"], "%Y-%m-%d").strftime("%d.%m.%y" if history else "%d.%m"),
         "reason": _penalty_reason(r, lang), "amount": r["amount"] or "",
         "auto": (r["reason"] or "").startswith("late"), "paid": bool(r["paid_at"]),
         "day_iso": r["day"], "peni": (r["kind"] or "") == "peni", "peni_days": r["peni_days"] or 0,
         "paid_at": parse(r["paid_at"]).strftime("%d.%m") if r["paid_at"] else ""}
        for r in rows
    ]


def penalties_month(c, uid) -> int:
    return c.execute(
        "SELECT COUNT(*) FROM penalties WHERE user_id=? AND day >= ?", (uid, now().strftime("%Y-%m-01"))
    ).fetchone()[0]


# ---------- задачи ----------

def add_task(uid: int, title: str, template_id: int = None, by: int = None, pen: tuple = None) -> int:
    """by — кто поставил (если не руководитель — подпись «Поставил(а): …» в уведомлении).
    pen — штраф, который выпишется, если задачу вернут как невыполненную: ("nopeni"|"peni", сумма)."""
    title = title.strip()[:500]
    pk, pa = (pen or (None, None))
    with db() as c:
        cur = c.execute(
            "INSERT INTO tasks(user_id, title, created_at, template_id, pen_kind, pen_amount) VALUES(?, ?, ?, ?, ?, ?)",
            (uid, title, now().strftime(FMT), template_id, pk, pa)
        )
        L = staff_lang(uid)
        notify(c, uid, st.s(L, "task_new", t=("🔁 " if template_id else "") + title)
               + (st.s(L, "task_from", n=name(by)) if by and not is_admin(by) else ""))
        return cur.lastrowid


# ---------- повторяющиеся задачи (каждый день / каждую неделю) ----------

RECURRING_TIME = getattr(config, "RECURRING_TASKS_TIME", "07:00")  # во сколько утром появляются задачи


def _template_due(tpl, day) -> bool:
    """Нужно ли сегодня создать задачу по шаблону.
    Каждый день — только в рабочие дни сотрудника (по его графику); каждую неделю — в выбранный день."""
    emp = employee(tpl["user_id"])
    if not emp:
        return False
    if tpl["repeat"] == "weekly":
        return day.weekday() == tpl["weekday"]
    return day_shift(emp, day) is not None


def _spawn(tpl, day) -> bool:
    """Создать сегодняшнюю задачу по шаблону (один раз в день; если прошлая ещё не закрыта — не дублировать)."""
    if not flag_once(f"rtask:{tpl['id']}:{day:%Y-%m-%d}"):
        return False
    with db() as c:
        if c.execute("SELECT 1 FROM tasks WHERE template_id=? AND status IN ('open', 'review')", (tpl["id"],)).fetchone():
            return False
    pen = (tpl["pen_kind"], tpl["pen_amount"] or "") if tpl["pen_kind"] else None  # штраф шаблона — на каждую новую задачу
    add_task(tpl["user_id"], tpl["title"], template_id=tpl["id"], pen=pen)
    return True


def add_recurring(uid: int, title: str, repeat: str, weekday=None, pen: tuple = None):
    """Руководитель ставит повторяющуюся задачу. Если сегодня подходящий день — первая задача сразу.
    pen — штраф за невыполнение для каждой задачи повтора: ("nopeni"|"peni", сумма)."""
    title = (title or "").strip()[:500]
    pk, pa = (pen or (None, None))
    if repeat not in ("daily", "weekly") or not title or not employee(uid):
        return False, "Выберите сотрудника, задачу и повтор."
    if repeat == "weekly":
        try:
            weekday = int(weekday)
        except (TypeError, ValueError):
            return False, "Выберите день недели."
        if not 0 <= weekday <= 6:
            return False, "Выберите день недели."
    else:
        weekday = None
    with db() as c:
        tid = c.execute("INSERT INTO task_templates(user_id, title, repeat, weekday, created_at, pen_kind, pen_amount) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?)",
                        (uid, title, repeat, weekday, now().strftime(FMT), pk, pa)).lastrowid
        tpl = c.execute("SELECT * FROM task_templates WHERE id=?", (tid,)).fetchone()
    when = "каждый рабочий день" if repeat == "daily" else f"каждый {WEEKDAYS[weekday]}"
    fine = (f" · штраф за невыполнение: {'с пеней' if pk == 'peni' else 'без пени'}" + (f", {pa}" if pa else "")) if pk else ""
    first = " · первая — уже сегодня" if _template_due(tpl, now()) and _spawn(tpl, now()) else ""
    return True, f"🔁 Задача {when}: {name(uid)}{fine}{first}"


def stop_recurring(tid: int):
    with db() as c:
        r = c.execute("SELECT * FROM task_templates WHERE id=? AND active=1", (tid,)).fetchone()
        if not r:
            return False, "Повторяющаяся задача не найдена."
        c.execute("UPDATE task_templates SET active=0 WHERE id=?", (tid,))
    return True, f"Повтор остановлен: {r['title']}"


def recurring_list(c, uid) -> list:
    return [{"id": r["id"], "title": r["title"],
             "when": "каждый день" if r["repeat"] == "daily" else f"каждый {WEEKDAYS[r['weekday']]}"}
            for r in c.execute("SELECT * FROM task_templates WHERE user_id=? AND active=1 ORDER BY id", (uid,))]


def spawn_recurring() -> int:
    """Из цикла бота: утром (RECURRING_TIME) создать сегодняшние повторяющиеся задачи."""
    t = now()
    if t.strftime("%H:%M") < RECURRING_TIME:
        return 0
    with db() as c:
        tpls = c.execute("SELECT * FROM task_templates WHERE active=1").fetchall()
    return sum(1 for tpl in tpls if _template_due(tpl, t) and _spawn(tpl, t))


def _unfinished(c, uid) -> list:
    """Незакрытые задачи на сегодня — от руководителя и свои (перенесённые на будущее не считаются).
    Пока они не закрыты, уход отметить нельзя."""
    return c.execute("SELECT id, title, status, due_date, template_id FROM tasks WHERE user_id=? AND status IN ('open', 'review') "
                     "AND (due_date IS NULL OR due_date <= ?) AND COALESCE(soft, 0)=0 ORDER BY id",  # soft — напоминание, уход не блокирует
                     (uid, now().strftime("%Y-%m-%d"))).fetchall()


def _all_open(c, uid) -> list:
    """Все незакрытые задачи, включая перенесённые на будущие дни."""
    return c.execute("SELECT id, title, status, due_date, template_id, self, pen_kind, pen_amount, pen_done FROM tasks WHERE user_id=? AND status IN ('open', 'review') "
                     "ORDER BY due_date IS NOT NULL, due_date, id", (uid,)).fetchall()


def _due_label(due: str, lang=None):
    """'2026-11-24' -> 'Вт 24.11', если дата в будущем; иначе None."""
    if not due or due <= now().strftime("%Y-%m-%d"):
        return None
    d = datetime.strptime(due, "%Y-%m-%d")
    return f"{st.WEEKDAYS[st.lang_of(lang)][d.weekday()]} {d:%d.%m}"


def next_workday(uid: int) -> datetime:
    """Следующий рабочий день сотрудника по его графику (выходные пропускаются)."""
    emp = employee(uid)
    d = now() + timedelta(days=1)
    for _ in range(14):
        if not emp or day_shift(emp, d) is not None:
            return d
        d += timedelta(days=1)
    return now() + timedelta(days=1)


SELF_TASKS_MAX = 20


def add_self_task(uid: int, title: str, day: str = "today"):
    """Сотрудник сам ставит себе задачу на любой день: day = today / tomorrow / YYYY-MM-DD.
    Выполнение, как и у задач руководителя, принимает руководитель; пока задача на сегодня не принята — уход не отметить."""
    L = staff_lang(uid)
    title = str(title or "").strip()[:300]
    if not employee(uid):
        return False, st.s(L, "not_staff")
    if not title:
        return False, st.s(L, "self_task_empty")
    if day in ("today", "tomorrow", "", None):
        due = (now() + timedelta(days=1 if day == "tomorrow" else 0)).strftime("%Y-%m-%d")
    else:
        try:
            d = datetime.strptime(str(day)[:10], "%Y-%m-%d").date()
        except ValueError:
            return False, st.s(L, "self_task_bad_date")
        if d < now().date() or d > now().date() + timedelta(days=365):
            return False, st.s(L, "self_task_bad_date")
        due = d.strftime("%Y-%m-%d")
    with db() as c:
        n = c.execute("SELECT COUNT(*) FROM tasks WHERE user_id=? AND self=1 AND status!='done'", (uid,)).fetchone()[0]
        if n >= SELF_TASKS_MAX:
            return False, st.s(L, "self_task_limit", n=SELF_TASKS_MAX)
        c.execute("INSERT INTO tasks(user_id, title, created_at, due_date, self) VALUES(?, ?, ?, ?, 1)",
                  (uid, title, now().strftime(FMT), due))
    if due == now().strftime("%Y-%m-%d"):
        return True, st.s(L, "self_task_added")
    dd = datetime.strptime(due, "%Y-%m-%d")
    return True, st.s(L, "self_task_added_on", d=f"{st.WEEKDAYS[L][dd.weekday()]} {dd:%d.%m}")


def delete_self_task(uid: int, task_id: int):
    """Удалять задачи сотрудник не может — только руководитель (в «Команде»)."""
    return False, st.s(staff_lang(uid), "self_task_no_delete")


def tasks(uid: int) -> list:
    L = staff_lang(uid)
    with db() as c:
        rows = c.execute(
            "SELECT * FROM tasks WHERE user_id=? ORDER BY status='done', id DESC LIMIT 50", (uid,)
        ).fetchall()
    return [
        {"id": r["id"], "title": r["title"], "created": parse(r["created_at"]).strftime("%d.%m %H:%M"),
         "status": r["status"], "done": r["status"] == "done", "due": _due_label(r["due_date"], L),
         "repeat": bool(r["template_id"]), "self": bool(r["self"])}
        for r in rows
    ]


def complete_task(task_id: int, uid: int):
    """Сотрудник нажал «Готово» — задача уходит руководителю на проверку."""
    L = staff_lang(uid)
    with db() as c:
        r = c.execute("SELECT * FROM tasks WHERE id=? AND user_id=?", (task_id, uid)).fetchone()
        if not r:
            return False, st.s(L, "task_not_found")
        if r["status"] == "done":
            return False, st.s(L, "task_already_done")
        if r["status"] == "review":
            return False, st.s(L, "task_already_review")
        c.execute("UPDATE tasks SET status='review' WHERE id=?", (task_id,))
        own = " (поставил(а) себе сам(а))" if r["self"] else ""
        notify_admins(c, f"📝 {name(uid)} выполнил(а) задачу{own} — проверьте:\n{r['title']}",
                      [[("✅ Принять", f"task:ok:{task_id}"), ("↩️ Вернуть", f"task:back:{task_id}")],
                       [("📅 Оставить на завтра", f"task:later:{task_id}")]])
    return True, st.s(L, "task_sent")


def review_task(task_id: int, action):
    """Руководитель: action = "ok" (принять), "back" (вернуть) или "later" (на завтра).
    Для совместимости True/False = принять/вернуть."""
    if action is True:
        action = "ok"
    elif action is False:
        action = "back"
    with db() as c:
        r = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not r:
            return False, "Задача не найдена (возможно, удалена)."
        if r["status"] == "done":
            return False, "Задача уже принята."
        if action == "later":
            d = next_workday(r["user_id"])
            label = f"{WEEKDAYS[d.weekday()]} {d:%d.%m}"
            c.execute("UPDATE tasks SET status='open', due_date=? WHERE id=?", (d.strftime("%Y-%m-%d"), task_id))
            left = len(_unfinished(c, r["user_id"]))
            L = staff_lang(r["user_id"])
            extra = st.s(L, "none_left_moved") if not left else st.s(L, "left_today", n=left)
            notify(c, r["user_id"], st.s(L, "task_moved", d=f"{st.WEEKDAYS[L][d.weekday()]} {d:%d.%m}", t=r["title"]) + extra)
            return True, f"📅 Перенесено на {label}: {r['title']}"
        if action == "ok":
            c.execute("UPDATE tasks SET status='done', done_at=? WHERE id=?", (now().strftime(FMT), task_id))
            left = len(_unfinished(c, r["user_id"]))
            L = staff_lang(r["user_id"])
            extra = st.s(L, "none_left") if not left else st.s(L, "left", n=left)
            notify(c, r["user_id"], st.s(L, "task_accepted", t=r["title"]) + extra)
            return True, f"✅ Принято: {r['title']}"
        c.execute("UPDATE tasks SET status='open' WHERE id=?", (task_id,))
        notify(c, r["user_id"], st.s(staff_lang(r["user_id"]), "task_returned", t=r["title"]))
        extra = ""
        if r["pen_kind"] and not r["pen_done"]:
            _insert_penalty(c, r["user_id"], f"Задача не выполнена: {r['title']}", r["pen_amount"] or "",
                            r["pen_kind"] == "peni")
            c.execute("UPDATE tasks SET pen_done=1 WHERE id=?", (task_id,))
            extra = " · выписан штраф"
        return True, f"↩️ Возвращено: {r['title']}{extra}"


def set_task_penalty(task_id: int, kind: str, amount: str = "") -> tuple:
    """Привязать штраф к задаче (kind: "nopeni" / "peni", пусто — убрать). Пока штраф не выписан."""
    kind = kind if kind in ("nopeni", "peni") else None
    if kind == "peni" and not _digits(amount):
        return False, "Для штрафа «с пеней» укажите сумму."
    with db() as c:
        r = c.execute("SELECT pen_done FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not r:
            return False, "Задача не найдена."
        if r["pen_done"]:
            return False, "Штраф по этой задаче уже выписан."
        c.execute("UPDATE tasks SET pen_kind=?, pen_amount=? WHERE id=?",
                  (kind, (amount or "").strip()[:50] if kind else None, task_id))
    return True, "Штраф привязан к задаче." if kind else "Штраф у задачи убран."


def delete_task(task_id: int):
    with db() as c:
        c.execute("DELETE FROM tasks WHERE id=?", (task_id,))


# ---------- команда (для руководителя) ----------

def team() -> list:
    t = now()
    today = t.strftime("%Y-%m-%d")
    out = []
    with db() as c:
        for uid in config.EMPLOYEES:
            emp = employee(uid)
            _close_stale(c, uid)
            s = _open_session(c, uid)
            first = c.execute(
                "SELECT * FROM sessions WHERE user_id=? AND check_in >= ? ORDER BY id LIMIT 1", (uid, today)
            ).fetchone()
            last = c.execute(
                "SELECT * FROM sessions WHERE user_id=? AND check_in >= ? ORDER BY id DESC LIMIT 1", (uid, today)
            ).fetchone()
            if s:
                status, icon = f"на месте с {s['check_in'][11:16]}", "🟢"
            elif first:
                status, icon = f"ушёл(ла) в {last['check_out'][11:16]}", "⚪️"
            elif is_free_day(emp, t):
                status, icon = "сегодня не отмечался(ась)", "⚪️"
            elif workday(emp, t) and t <= window(emp, "in", t)[1]:
                status, icon = f"смена с {shift_start(emp, t)}", "🕘"
            elif workday(emp, t):
                status, icon = "не пришёл(ла)", "🔴"
            else:
                status, icon = "выходной", "🌙"
            open_tasks = _all_open(c, uid)
            out.append({
                "id": uid,
                "name": emp["name"],
                "role": emp.get("role", "Сотрудник"),
                "schedule": schedule_text(emp, t),
                "week": week_list(emp),
                "icon": icon,
                "status": status,
                "late": fmt_min(first["late_min"]) if first and first["late_min"] else None,
                "rests": rests_for(uid, now().strftime("%Y-%m")),
                "rest_stats": rest_stats(uid),
                "penalties_month": penalties_month(c, uid),
                "penalties": penalties_list(c, uid),
                "penalties_total": penalties_total(c, uid),
                "penalties_active": penalties_active(c, uid),
                "on_site_since": s["check_in"] if s else "",
                "autoclose": autoclose_view(uid),
                "penalties_history": penalties_list(c, uid, history=True),
                "total_hours": round(_hours(c, uid) + emp.get("hours_before", 0), 1),
                "tasks": [{"id": r["id"], "title": r["title"], "status": r["status"],
                           "due": _due_label(r["due_date"]), "repeat": bool(r["template_id"]),
                           "self": bool(r["self"]), "pen": r["pen_kind"] or "", "pen_amount": r["pen_amount"] or "",
                           "pen_done": bool(r["pen_done"])} for r in open_tasks],
                "recurring": recurring_list(c, uid),
            })
    return out


# ---------- очередь уведомлений (их отправляет бот) ----------

def pending_outbox(limit: int = 20) -> list:
    with db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM outbox WHERE sent=0 ORDER BY id LIMIT ?", (limit,))]


def mark_sent(msg_id: int, failed: bool = False):
    with db() as c:
        c.execute("UPDATE outbox SET sent=1, failed=? WHERE id=?", (int(failed), msg_id))


# ---------- счётчик альбомов фотографа ----------

def log_relay_post(items: int):
    t = now()
    with db() as c:
        c.execute("INSERT INTO relay_posts(day, created_at, items) VALUES(?, ?, ?)",
                  (t.strftime("%Y-%m-%d"), t.strftime(FMT), items))


def relay_posts_today() -> int:
    with db() as c:
        return c.execute("SELECT COUNT(*) FROM relay_posts WHERE day=?", (now().strftime("%Y-%m-%d"),)).fetchone()[0]


def flag_once(name: str) -> bool:
    """True только в первый раз для этого имени (например 'tease:2026-11-21')."""
    with db() as c:
        cur = c.execute("INSERT OR IGNORE INTO flags(name, value) VALUES(?, ?)", (name, now().strftime(FMT)))
        return cur.rowcount == 1


# ---------- подтверждение прихода кружком ----------

PROOF_REQUIRED = getattr(config, "PROOF_REQUIRED", False)
PROOF_MINUTES = getattr(config, "PROOF_MINUTES", 3)
PROOF_MIN_SECONDS = getattr(config, "PROOF_MIN_SECONDS", 3)
PROOF_PROMPT = (
    "📹 Запишите кружок, чтобы подтвердить приход.\n\n"
    "🔢 Скажите в кружке вслух число: <b>{code}</b>\n\n"
    "Нажмите на 🎤 справа внизу — значок станет 📷. Затем зажмите его и запишите видео "
    "(не короче {min_sec} сек).\n"
    "⏳ У вас {minutes} мин."
)


def start_proof(uid: int):
    """Нажата кнопка «Пришёл»: проверяем, можно ли, и ждём кружок."""
    ok, msg = check_in(uid, dry_run=True)
    if not ok:
        return False, msg
    import secrets
    t = now()
    code = str(secrets.randbelow(90) + 10)  # случайное число 10–99
    with db() as c:
        c.execute("INSERT INTO proof_pending(user_id, pressed_at, expires_at, code) VALUES(?, ?, ?, ?) "
                  "ON CONFLICT(user_id) DO UPDATE SET pressed_at=excluded.pressed_at, "
                  "expires_at=excluded.expires_at, code=excluded.code",
                  (uid, t.strftime(FMT), (t + timedelta(minutes=PROOF_MINUTES)).strftime(FMT), code))
    return True, st.s(staff_lang(uid), "proof_prompt", minutes=PROOF_MINUTES, code=code, min_sec=PROOF_MIN_SECONDS)


def proof_code(uid: int) -> str:
    """Число, которое нужно сказать в видео (для записи прямо в кабинете)."""
    with db() as c:
        r = c.execute("SELECT code FROM proof_pending WHERE user_id=?", (uid,)).fetchone()
    return r[0] if r else ""


def proof_pending(uid: int) -> bool:
    with db() as c:
        r = c.execute("SELECT expires_at FROM proof_pending WHERE user_id=?", (uid,)).fetchone()
    return bool(r) and parse(r[0]) >= now()


def take_proof(uid: int, file_unique_id: str = "", duration: int = 0, forwarded: bool = False):
    """Пришёл кружок: проверяем и засчитываем приход по времени нажатия кнопки.
    Возвращает (ok, сообщение, код)."""
    L = staff_lang(uid)
    btn = st.s(L, "btn_in")
    with db() as c:
        r = c.execute("SELECT pressed_at, expires_at, code FROM proof_pending WHERE user_id=?", (uid,)).fetchone()
        if not r:
            return False, st.s(L, "proof_first", btn=btn), None
        if parse(r[1]) < now():
            c.execute("DELETE FROM proof_pending WHERE user_id=?", (uid,))
            return False, st.s(L, "proof_expired", btn=btn), None
        # дальше — ошибки, которые можно исправить, пока время не вышло (запрос не удаляем)
        if forwarded:
            return False, st.s(L, "proof_forwarded"), None
        if duration < PROOF_MIN_SECONDS:
            return False, st.s(L, "proof_short", sec=PROOF_MIN_SECONDS), None
        if file_unique_id and c.execute("SELECT 1 FROM proof_used WHERE file_unique_id=?", (file_unique_id,)).fetchone():
            notify_admins(c, f"🚨 {name(uid)} отправил(а) кружок, который уже присылался раньше. Приход не засчитан.")
            return False, st.s(L, "proof_reused"), None
        c.execute("DELETE FROM proof_pending WHERE user_id=?", (uid,))
        if file_unique_id:
            c.execute("INSERT OR IGNORE INTO proof_used(file_unique_id, user_id, used_at) VALUES(?, ?, ?)",
                      (file_unique_id, uid, now().strftime(FMT)))
    ok, msg = check_in(uid, t=parse(r[0]), notify_boss=False)
    return ok, msg, r[2]


def last_checkin(uid: int):
    """('09:05', 5) — время последнего прихода и опоздание в минутах (для сообщения руководителю)."""
    with db() as c:
        r = c.execute("SELECT check_in, late_min FROM sessions WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    return (r["check_in"][11:16], r["late_min"] or 0) if r else ("—", 0)


def expired_proofs() -> list:
    """Кто нажал «Пришёл», но не прислал кружок вовремя (удаляем и возвращаем ID)."""
    t = now().strftime(FMT)
    with db() as c:
        ids = [r[0] for r in c.execute("SELECT user_id FROM proof_pending WHERE expires_at < ?", (t,))]
        c.execute("DELETE FROM proof_pending WHERE expires_at < ?", (t,))
    return ids


# ---------- клиенты (все, кто не сотрудник и не руководитель) ----------

def is_client(uid: int) -> bool:
    return not employee(uid) and not is_admin(uid)


def get_client(uid: int):
    with db() as c:
        r = c.execute("SELECT * FROM clients WHERE user_id=?", (uid,)).fetchone()
    return dict(r) if r else None


def export_clients() -> str:
    """CSV всех, кто есть в боте клиентов: Telegram ID, имя, телефон, @username, язык, дата. Возвращает путь к файлу."""
    import csv
    d = os.path.join(config.DATA_DIR, "exports")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"klienty_bot_{now():%Y%m%d_%H%M}.csv")
    with db() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(clients)")}
        rows = c.execute("SELECT * FROM clients ORDER BY created_at").fetchall()
    with open(path, "w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig — Excel открывает кириллицу правильно
        w = csv.writer(f, delimiter=";")
        w.writerow(["telegram_id", "имя", "телефон", "username", "язык", "в боте с"])
        for r in rows:
            w.writerow([r["user_id"], client_full_name(dict(r)) if "first_name" in cols else "", r["phone"] or "",
                        ("@" + r["username"]) if r["username"] else "", r["lang"] if "lang" in cols else "",
                        (r["created_at"] or "")[:16]])
    return path


def xlsx_to_text(data: bytes) -> str:
    """Excel (.xlsx) → текст «ячейка;ячейка» по строкам, первый лист. Без сторонних библиотек (xlsx — это zip с XML)."""
    import io
    import re
    import zipfile
    import xml.etree.ElementTree as ET
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    z = zipfile.ZipFile(io.BytesIO(data))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns):
            shared.append("".join(t.text or "" for t in si.iter("{%s}t" % ns["m"])))
    sheets = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
    if not sheets:
        return ""
    lines = []
    for row in ET.fromstring(z.read(sheets[0])).iter("{%s}row" % ns["m"]):
        cells = []
        for c in row.findall("m:c", ns):
            v, t = c.find("m:v", ns), c.get("t")
            if t == "s" and v is not None:
                val = shared[int(v.text)]
            elif t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter("{%s}t" % ns["m"]))
            else:
                val = v.text if v is not None else ""
                try:  # числа Excel: 6834141071.0 / 6.834141071E9 → 6834141071
                    f = float(val)
                    if f.is_integer():
                        val = str(int(f))
                except (TypeError, ValueError):
                    pass
            cells.append(str(val or "").strip())
        if any(cells):
            lines.append(";".join(cells))
    return "\n".join(lines)


def import_clients(text: str, filename: str = "", by: int = 0) -> dict:
    """Загрузить прежних подписчиков бота клиентов из текста/CSV: в каждой строке Telegram ID,
    по желанию — номер телефона и имя. Уже известных не трогаем (только дополняем пустой номер).
    Каждый импорт записывается в журнал (client_imports), чтобы его можно было отменить."""
    import re
    added = existing = updated = 0
    bad = []
    seen = set()
    rows = []  # (user_id, action, old_phone)
    for line in str(text or "").splitlines():
        line = line.strip().strip("\ufeff")
        if not line:
            continue
        tokens = [t for t in re.split(r"[;,\t|]+|\s{2,}", line) if t.strip()]
        uid = phone = None
        name_parts = []
        for t in tokens:
            t = t.strip().strip('"').strip("'")
            d = re.sub(r"[\s()+-]", "", t)
            if d.isdigit() and (t.lstrip().startswith("+") or (len(d) == 12 and d.startswith("998"))) and not phone:
                phone = "+" + d
            elif d.isdigit() and 5 <= len(d) <= 15 and not uid:
                uid = int(d)
            elif not d.isdigit() and t:
                name_parts.append(t)
        if not uid:
            if re.search(r"\d", line):
                bad.append(line[:60])
            continue  # заголовок таблицы и т.п.
        if uid in seen:
            continue
        seen.add(uid)
        name = " ".join(name_parts)[:60] or None
        with db() as c:
            old = c.execute("SELECT phone FROM clients WHERE user_id=?", (uid,)).fetchone()
            if old:
                existing += 1
                if phone and not old["phone"]:
                    c.execute("UPDATE clients SET phone=? WHERE user_id=?", (phone, uid))
                    rows.append((uid, "phone", None))
                    updated += 1
                continue
            c.execute("INSERT INTO clients(user_id, phone, first_name, created_at, source) VALUES(?, ?, ?, ?, 'import')",
                      (uid, phone, name, now().strftime(FMT)))
            rows.append((uid, "added", None))
            added += 1
    with db() as c:
        cur = c.execute("INSERT INTO client_imports(at, filename, by_uid, total, added, updated, existing, bad) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                        (now().strftime(FMT), (filename or "")[:120], by, len(seen), added, updated, existing, len(bad)))
        iid = cur.lastrowid
        c.executemany("INSERT INTO client_import_rows(import_id, user_id, action, old_phone) VALUES(?, ?, ?, ?)",
                      [(iid, u, a, o) for u, a, o in rows])
    return {"import_id": iid, "added": added, "existing": existing, "bad": bad[:10], "bad_count": len(bad)}


def _untouched_sql() -> str:
    # клиент не менялся после импорта: сам не регистрировался в боте, нет имени из BILLZ, нет синхронизации
    return ("source='import' AND lang IS NULL AND last_name IS NULL AND billz_id IS NULL "
            "AND billz_synced IS NULL AND (tier IS NULL OR tier='bronza')")


def list_imports(limit: int = 40) -> list:
    """Журнал импортов: новые сверху. live — сколько добавленных клиентов ещё можно убрать."""
    with db() as c:
        rows = c.execute("SELECT * FROM client_imports ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            live = c.execute(
                f"SELECT COUNT(*) FROM client_import_rows ir JOIN clients c ON c.user_id = ir.user_id "
                f"WHERE ir.import_id=? AND ir.action='added' AND {_untouched_sql()}", (r["id"],)).fetchone()[0]
            out.append({"id": r["id"], "at": r["at"], "filename": r["filename"] or "без имени файла",
                        "total": r["total"], "added": r["added"], "updated": r["updated"],
                        "existing": r["existing"], "bad": r["bad"], "undone_at": r["undone_at"],
                        "live": live, "note": r["note"] or ""})
    return out


def undo_import(import_id: int, dry: bool = False) -> dict:
    """Отменить импорт: удалить клиентов, которых он добавил, и вернуть старые номера.
    Клиентов, которые уже сами зарегистрировались или связаны с BILLZ, не трогаем — считаем отдельно.
    dry=True — только посчитать, без изменений."""
    with db() as c:
        r = c.execute("SELECT * FROM client_imports WHERE id=?", (import_id,)).fetchone()
        if not r:
            return {"ok": False, "msg": "Импорт не найден"}
        if r["undone_at"]:
            return {"ok": False, "msg": "Этот импорт уже отменён"}
        added = c.execute("SELECT user_id FROM client_import_rows WHERE import_id=? AND action='added'",
                          (import_id,)).fetchall()
        ids = [x["user_id"] for x in added]
        removable = c.execute(
            f"SELECT COUNT(*) FROM clients WHERE user_id IN (SELECT user_id FROM client_import_rows "
            f"WHERE import_id=? AND action='added') AND {_untouched_sql()}", (import_id,)).fetchone()[0]
        kept = len(ids) - removable
        phones = c.execute("SELECT COUNT(*) FROM client_import_rows WHERE import_id=? AND action='phone'",
                           (import_id,)).fetchone()[0]
        if dry:
            return {"ok": True, "dry": True, "remove": removable, "kept": kept, "phones": phones}
        c.execute(f"DELETE FROM clients WHERE user_id IN (SELECT user_id FROM client_import_rows "
                  f"WHERE import_id=? AND action='added') AND {_untouched_sql()}", (import_id,))
        c.execute("UPDATE clients SET phone=(SELECT old_phone FROM client_import_rows ir "
                  "WHERE ir.import_id=? AND ir.action='phone' AND ir.user_id=clients.user_id) "
                  "WHERE user_id IN (SELECT user_id FROM client_import_rows WHERE import_id=? AND action='phone')",
                  (import_id, import_id))
        c.execute("UPDATE client_imports SET undone_at=? WHERE id=?", (now().strftime(FMT), import_id))
    return {"ok": True, "dry": False, "removed": removable, "kept": kept, "phones": phones,
            "msg": f"Импорт отменён: удалено {removable}, оставлено {kept} (уже пользуются ботом или связаны с BILLZ)"}


def adopt_legacy_imports() -> None:
    """Однократно: клиенты, добавленные импортом до появления журнала, попадают в журнал
    группами по минуте добавления — чтобы их тоже можно было увидеть и отменить."""
    with db() as c:
        groups = c.execute(
            "SELECT substr(created_at, 1, 16) AS m, COUNT(*) AS n FROM clients "
            "WHERE source='import' AND user_id NOT IN (SELECT user_id FROM client_import_rows) "
            "GROUP BY m ORDER BY m").fetchall()
        for g in groups:
            cur = c.execute("INSERT INTO client_imports(at, filename, total, added, updated, existing, bad, note) "
                            "VALUES(?, ?, ?, ?, 0, 0, 0, ?)",
                            (g["m"] + ":00", "импорт до журнала", g["n"], g["n"], "создан автоматически"))
            c.execute("INSERT INTO client_import_rows(import_id, user_id, action, old_phone) "
                      "SELECT ?, user_id, 'added', NULL FROM clients WHERE source='import' AND substr(created_at,1,16)=? "
                      "AND user_id NOT IN (SELECT user_id FROM client_import_rows)", (cur.lastrowid, g["m"]))


def save_client(uid: int, phone: str = None, first_name: str = "", username: str = "") -> bool:
    """Запомнить клиента. Возвращает True, если это новый клиент.
    Имя из Telegram записывается, только пока клиент не ввёл своё."""
    phone = ("+" + phone.lstrip("+")) if phone else None
    with db() as c:
        old = c.execute("SELECT phone FROM clients WHERE user_id=?", (uid,)).fetchone()
        if old:
            c.execute("UPDATE clients SET phone=COALESCE(?, phone), "
                      "first_name=CASE WHEN last_name IS NULL AND ?<>'' THEN ? ELSE first_name END, "
                      "username=COALESCE(NULLIF(?, ''), username) WHERE user_id=?",
                      (phone, first_name, first_name, username, uid))
            return False
        c.execute("INSERT INTO clients(user_id, phone, first_name, username, created_at) VALUES(?, ?, ?, ?, ?)",
                  (uid, phone, first_name, username, now().strftime(FMT)))
        return True


def clients_stats() -> dict:
    with db() as c:
        total = c.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
        with_phone = c.execute("SELECT COUNT(*) FROM clients WHERE phone IS NOT NULL").fetchone()[0]
    return {"total": total, "with_phone": with_phone}


# ---------- новости для клиентов ----------

def add_news(text: str = "", texts: dict = None) -> int:
    """Новость для клиентов. texts — {'uz': ..., 'ru': ..., 'en': ...}: каждый клиент видит свой язык."""
    import json
    import i18n
    texts = {k: v[:2000] for k, v in i18n.clean_texts(texts).items()}
    if not texts and text.strip():
        texts = {i18n.DEFAULT: text.strip()[:2000]}
    main = i18n.pick(texts, "ru")
    with db() as c:
        return c.execute("INSERT INTO news(text, texts, created_at) VALUES(?, ?, ?)",
                         (main, json.dumps(texts, ensure_ascii=False), now().strftime(FMT))).lastrowid


def news_list(limit: int = 10, lang: str = None) -> list:
    """lang — язык клиента (текст на его языке); без lang — для руководителя (по-русски, если есть)."""
    import json
    import i18n
    with db() as c:
        rows = c.execute("SELECT * FROM news ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        texts = json.loads(r["texts"]) if r["texts"] else {}
        out.append({"id": r["id"], "text": (i18n.pick(texts, lang or "ru") if texts else r["text"]),
                    "langs": [k for k in i18n.LANGS if texts.get(k)],
                    "date": parse(r["created_at"]).strftime("%d.%m.%Y")})
    return out


def delete_news(news_id: int):
    with db() as c:
        c.execute("DELETE FROM news WHERE id=?", (news_id,))


CLIENT_TIERS = getattr(config, "CLIENT_TIERS", {"bronza": {"title": "Bronza", "emoji": "🥉"}})


def tier_of(cl) -> str:
    key = (cl or {}).get("tier") or "bronza"
    return key if key in CLIENT_TIERS else next(iter(CLIENT_TIERS))


def tier_title(key: str) -> str:
    t = CLIENT_TIERS.get(key, {})
    return f"{t.get('emoji', '')} {t.get('title', key)}".strip()


def set_client_tier(uid: int, tier: str):
    import i18n
    if tier not in CLIENT_TIERS:
        return False, "Такого статуса нет."
    with db() as c:
        r = c.execute("SELECT tier, first_name, lang FROM clients WHERE user_id=?", (uid,)).fetchone()
        if not r:
            return False, "Клиент не найден."
        c.execute("UPDATE clients SET tier=? WHERE user_id=?", (tier, uid))
        bid = c.execute("SELECT billz_id FROM clients WHERE user_id=?", (uid,)).fetchone()["billz_id"]
        if bid:  # статус привязан и к клиенту магазина — не потеряется, если клиент выйдет и войдёт снова
            c.execute("INSERT OR REPLACE INTO store_tiers(billz_id, tier, set_at) VALUES(?, ?, ?)",
                      (bid, tier, now().strftime(FMT)))
        if (r["tier"] or "bronza") != tier:  # сообщение — всегда в бот клиентов XUPING Bonus (и сотруднику-клиенту)
            c.execute("INSERT INTO outbox(chat_id, text, via) VALUES(?, ?, 'client')",
                      (uid, i18n.t(r["lang"], "tier_changed", tier=tier_title(tier))))
    return True, f"{r['first_name'] or uid}: {tier_title(tier)}"


CLIENT_FIELDS = {"phone", "first_name", "last_name", "birth_date", "lang", "step", "username",
                 "billz_id", "billz_balance", "billz_purchases", "billz_synced", "billz_debt", "purchases_notified", "debt_notified",
                 "billz_first", "billz_last", "last_purchase", "visits"}


# ---------- сегменты клиентов по покупкам (для постинга) ----------

SEGMENTS = {
    "idle30": "💤 Не покупали 30+ дней",
    "idle90": "👻 Пропали 90+ дней",
    "active14": "🔥 Покупали за 14 дней",
    "never": "🆕 Ещё не покупали",
}


def client_last_purchase() -> dict:
    """{user_id: 'YYYY-MM-DD' | None} — последняя покупка клиентов бота (из карточки и копии базы магазина)."""
    with db() as c:
        bot = [dict(r) for r in c.execute("SELECT user_id, phone, billz_id, last_purchase, billz_purchases FROM clients "
                                          "WHERE phone IS NOT NULL")]
        by_id = {r["id"]: r["last_tx"] for r in c.execute("SELECT id, last_tx FROM billz_clients WHERE last_tx IS NOT NULL")}
        by_tail = {r["phone_tail"]: r["last_tx"] for r in c.execute(
            "SELECT phone_tail, last_tx FROM billz_clients WHERE last_tx IS NOT NULL AND phone_tail IS NOT NULL")}
    out = {}
    for x in bot:
        dates = [d for d in (x["last_purchase"], by_id.get(x["billz_id"]), by_tail.get((x["phone"] or "")[-9:])) if d]
        out[x["user_id"]] = max(dates)[:10] if dates else None
    return out


def segment_uids(key: str) -> list:
    today = now().date()
    res = []
    for uid, d in client_last_purchase().items():
        days = (today - datetime.strptime(d, "%Y-%m-%d").date()).days if d else None
        if (key == "idle30" and days is not None and days >= 30) or (key == "idle90" and days is not None and days >= 90) \
                or (key == "active14" and days is not None and days <= 14) or (key == "never" and days is None):
            res.append(uid)
    return res


def set_store_tier(billz_id: str, tier: str):
    """Статус клиенту из базы магазина (даже если его ещё нет в боте). Когда он придёт в бот — статус применится."""
    if tier not in CLIENT_TIERS:
        return False, "Такого статуса нет."
    with db() as c:
        r = c.execute("SELECT * FROM billz_clients WHERE id=?", (billz_id,)).fetchone()
        if not r:
            return False, "Клиент не найден."
        c.execute("INSERT OR REPLACE INTO store_tiers(billz_id, tier, set_at) VALUES(?, ?, ?)",
                  (billz_id, tier, now().strftime(FMT)))
        bot = c.execute("SELECT user_id FROM clients WHERE billz_id=?", (billz_id,)).fetchone()
        if not bot and r["phone_tail"]:
            bot = c.execute("SELECT user_id FROM clients WHERE phone LIKE ?", ("%" + r["phone_tail"],)).fetchone()
    if bot:
        return set_client_tier(bot["user_id"], tier)
    name = " ".join(x for x in (r["first_name"], r["last_name"]) if x) or "Клиент"
    return True, f"{name}: {tier_title(tier)}"


def apply_store_tier(uid: int, billz_id: str) -> None:
    """Клиент бота связан с клиентом магазина — применить статус, выставленный ему в панели заранее."""
    with db() as c:
        r = c.execute("SELECT tier FROM store_tiers WHERE billz_id=?", (billz_id,)).fetchone()
        cl = c.execute("SELECT tier FROM clients WHERE user_id=?", (uid,)).fetchone()
    if r and cl and (cl["tier"] or "bronza") != r["tier"]:
        set_client_tier(uid, r["tier"])


def auto_tier(uid: int, purchases: float):
    """Статус по сумме покупок из BILLZ: выбирается самый высокий, чей порог min_purchases достигнут.
    Пороги — CLIENT_TIERS в config.py; пока у Silver/Gold порог None, статус ставит руководитель вручную
    (автоматически статус только повышается — понижать вручную выставленный не будем)."""
    order = list(CLIENT_TIERS)
    best = None
    for key in order:
        need = CLIENT_TIERS[key].get("min_purchases")
        if need is not None and purchases >= need:
            best = key
    cl = get_client(uid) or {}
    cur = tier_of(cl)
    if best and order.index(best) > order.index(cur):
        set_client_tier(uid, best)


def channel_open_url(chat_id=None) -> str:
    """Ссылка «Открыть канал» для участников: t.me/<имя>, если у канала есть публичное имя, иначе t.me/c/… (только участникам)."""
    chat_id = chat_id or getattr(config, "CLIENT_CHANNEL_ID", None)
    name_ = (flag_json("channel_username") or {}).get(str(chat_id))
    return f"https://t.me/{name_}" if name_ else f"https://t.me/c/{str(chat_id).removeprefix('-100')}/999999999"


def client_invite_code(new: bool = False) -> str:
    """Секретный код входа в клиентский бот (ссылка t.me/<бот>?start=<код>). new=True — выдать новый (старый перестанет работать)."""
    import secrets
    cur = (flag_json("client_invite") or {}).get("code")
    if cur and not new:
        return cur
    code = "x" + secrets.token_urlsafe(9).replace("-", "").replace("_", "")[:11]
    flag_json("client_invite", {"code": code, "at": now().strftime(FMT)})
    return code


def in_billz(phone: str) -> bool:
    """Есть ли номер в базе клиентов BILLZ: сначала копия базы (быстро), затем запрос в BILLZ."""
    import re
    tail = re.sub(r"\D", "", str(phone or ""))[-9:]
    if len(tail) < 9:
        return False
    with db() as c:
        if c.execute("SELECT 1 FROM billz_clients WHERE phone_tail=? LIMIT 1", (tail,)).fetchone():
            return True
    import erp  # noqa: E402
    try:
        return bool(erp.find_client(phone)) if erp.enabled() else False
    except Exception:  # noqa: BLE001
        return False


def erp_trial_client(phone: str):
    """Клиент RADI ERP с галочкой «XUPING Bonus из ERP (пробно)» по номеру — {id, name, birth} или None.
    Такого клиента XUPING Bonus пускает, даже если его нет в BILLZ (кабинет — из ERP, erp_testbot)."""
    import re
    tail = re.sub(r"\D", "", str(phone or ""))[-9:]
    if len(tail) < 9:
        return None
    try:
        with db() as c:
            r = c.execute("SELECT id, name, birth FROM shop_clients WHERE erp_trial>0 AND (phone LIKE ? OR COALESCE(phone2, '') LIKE ?) "
                          "LIMIT 1", ("%" + tail, "%" + tail)).fetchone()
    except Exception:  # noqa: BLE001 — старая база без ERP
        return None
    return dict(r) if r else None


def client_billz() -> bool:
    """Ходит ли бот клиентов (XUPING Bonus) в BILLZ. config.CLIENT_BILLZ=False — нет: вход, регистрация, кабинет и
    «спасибо за покупку» — без BILLZ (данные — из RADI ERP). Сотрудников / продажи из чата / копию продаж это не касается."""
    return bool(getattr(config, "CLIENT_BILLZ", True))


def erp_client(phone: str):
    """Клиент RADI ERP компании XUPING по номеру (не скрытый) — {id, name, birth} или None. Для входа в XUPING Bonus без BILLZ.
    У каждой компании свои клиенты (docs/ERP.md, «Компании отдельно»): клиент только RADI в XUPING Bonus не входит."""
    import re
    tail = re.sub(r"\D", "", str(phone or ""))[-9:]
    if len(tail) < 9:
        return None
    try:
        with db() as c:
            r = c.execute("SELECT id, name, birth FROM shop_clients sc JOIN shop_client_co m ON m.client_id=sc.id "
                          "AND m.company_id=1 AND m.hidden=0 WHERE (phone LIKE ? OR COALESCE(phone2, '') LIKE ?) ORDER BY id LIMIT 1",
                          ("%" + tail, "%" + tail)).fetchone()
    except Exception:  # noqa: BLE001 — старая база без ERP
        return None
    return dict(r) if r else None


def erp_purchases(uid: int) -> float:
    """Сумма покупок клиента бота в RADI ERP (компания XUPING), возвраты — минусом. Для «📢 Канал» без BILLZ."""
    cl = get_client(uid) or {}
    e = erp_client(cl.get("phone"))
    try:
        with db() as c:
            cid = e["id"] if e else (c.execute("SELECT id FROM shop_clients WHERE bot_uid=?", (uid,)).fetchone() or [None])[0]
            if not cid:
                return 0.0
            import erp_testbot
            r = c.execute("SELECT SUM(CASE WHEN status='return' THEN -1 ELSE 1 END * (amount - COALESCE(discount, 0))) "
                          "FROM shop_sales WHERE client_id=? AND status IN ('ok', 'return') AND company_id=?",
                          (cid, erp_testbot.XUPING_CO)).fetchone()
    except Exception:  # noqa: BLE001
        return 0.0
    return float(r[0] or 0) if r else 0.0


def client_allowed(uid: int) -> bool:
    """Можно ли этому человеку пользоваться клиентским ботом (закрытый вход)."""
    if not getattr(config, "CLIENT_INVITE_ONLY", False):
        return True
    if employee(uid) or is_admin(uid):
        return True
    cl = get_client(uid)
    if not cl:
        return False
    access = getattr(config, "CLIENT_ACCESS", "invite")
    if access not in ("billz", "erp"):
        return True
    if cl.get("billz_id") or uid in (flag_json("client_invited") or []):
        return True  # уже пущенный клиент BILLZ или пущен по секретной ссылке /invite
    import re
    tail = re.sub(r"\D", "", str(cl.get("phone") or ""))[-9:]
    if access == "erp":  # вход — только если номер есть в RADI ERP (BILLZ не спрашиваем)
        return len(tail) == 9 and bool(erp_client(tail))
    if len(tail) == 9:
        with db() as c:
            r = c.execute("SELECT id FROM billz_clients WHERE phone_tail=? LIMIT 1", (tail,)).fetchone()
        if r:
            update_client(uid, billz_id=r["id"])  # запомнить связь — дальше проверка мгновенная
            return True
        if erp_trial_client(tail):  # клиент RADI ERP «пробно» — в BILLZ его может не быть
            return True
    return False


def mark_invited(uid: int) -> None:
    lst = flag_json("client_invited") or []
    if uid not in lst:
        flag_json("client_invited", lst + [uid])


def blocked_clients_count() -> int:
    """Сколько клиентов в боте сейчас без доступа (номера нет в базе — BILLZ или RADI ERP — и не по ссылке)."""
    with db() as c:
        ids = [r[0] for r in c.execute("SELECT user_id FROM clients")]
    return sum(1 for u in ids if not client_allowed(u))


def reset_client(uid: int):
    """Клиент нажал «Выйти»: забываем язык, номер, имя, дату рождения и привязку к BILLZ —
    при следующем /start регистрация начнётся заново. Статус (Bronza/Silver/Gold) сохраняется."""
    with db() as c:
        c.execute("UPDATE clients SET lang=NULL, phone=NULL, first_name=NULL, last_name=NULL, birth_date=NULL, "
                  "step=NULL, billz_id=NULL, billz_balance=NULL, billz_purchases=NULL, billz_synced=NULL "
                  "WHERE user_id=?", (uid,))


def update_client(uid: int, **fields):
    """Обновить поля клиента (создаёт запись, если её нет)."""
    fields = {k: v for k, v in fields.items() if k in CLIENT_FIELDS}
    save_client(uid)
    if fields:
        with db() as c:
            c.execute(f"UPDATE clients SET {', '.join(k + '=?' for k in fields)} WHERE user_id=?",
                      (*fields.values(), uid))


def client_full_name(cl) -> str:
    """Имя и фамилия клиента: как записаны в магазине (если есть), иначе — как ввёл в боте."""
    cl = cl or {}
    if cl.get("billz_first"):
        return " ".join(x for x in (cl.get("billz_first"), cl.get("billz_last")) if x)
    return " ".join(x for x in (cl.get("first_name"), cl.get("last_name")) if x)


def client_first_name(cl) -> str:
    """Как обращаться к клиенту: имя из магазина, иначе из бота."""
    cl = cl or {}
    return (cl.get("billz_first") or cl.get("first_name") or "").strip()


def parse_birth(text: str):
    """'15.03.1995' / '15/03/1995' / '15-03-1995' -> '1995-03-15' или None."""
    import re
    m = re.fullmatch(r"\s*(\d{1,2})[./\-](\d{1,2})[./\-](\d{4})\s*", text or "")
    if not m:
        return None
    try:
        d = datetime(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None
    age = (now() - d).days / 365.25
    return d.strftime("%Y-%m-%d") if 5 <= age <= 110 else None


# ---------- клиентская база BILLZ (копия для раздела «Клиенты») ----------

def channel_link_get(uid: int, chat: int):
    """Действующая неиспользованная ссылка этого клиента (чтобы не плодить новые)."""
    with db() as c:
        r = c.execute("SELECT link FROM channel_links WHERE user_id=? AND chat_id=? AND used_at IS NULL AND expires>? "
                      "ORDER BY created_at DESC LIMIT 1",
                      (uid, chat, (now() + timedelta(minutes=10)).strftime(FMT))).fetchone()
    return r["link"] if r else None


def channel_link_add(link: str, uid: int, chat: int, expires) -> None:
    with db() as c:
        c.execute("INSERT OR REPLACE INTO channel_links(link, user_id, chat_id, created_at, expires) VALUES(?, ?, ?, ?, ?)",
                  (link, uid, chat, now().strftime(FMT), expires.strftime(FMT)))


def channel_link_owner(link: str):
    with db() as c:
        r = c.execute("SELECT user_id FROM channel_links WHERE link=? AND used_at IS NULL", (link,)).fetchone()
    return r["user_id"] if r else None


def channel_link_used(link: str) -> None:
    with db() as c:
        c.execute("UPDATE channel_links SET used_at=? WHERE link=?", (now().strftime(FMT), link))


def flag_json(name: str, value=None):
    """Служебная запись в flags в виде JSON: без value — прочитать, с value — сохранить."""
    with db() as c:
        if value is None:
            r = c.execute("SELECT value FROM flags WHERE name=?", (name,)).fetchone()
            try:
                return json.loads(r["value"]) if r else None
            except ValueError:
                return None
        c.execute("INSERT OR REPLACE INTO flags(name, value) VALUES(?, ?)", (name, json.dumps(value, ensure_ascii=False)))


def _bday(v):
    return datetime.strptime(v, "%Y-%m-%d").strftime("%d.%m.%Y") if v else None


def billz_base(q: str = "", offset: int = 0, limit: int = 50) -> dict:
    """Единый список клиентов: из бота + база магазина (BILLZ), один номер — одна строка.
    Сначала клиенты бота (со статусом), затем остальные из базы магазина (по дате последней покупки).
    offset листает только часть из базы магазина; клиенты бота приходят на первой странице."""
    q = str(q or "").strip()
    digits = "".join(ch for ch in q if ch.isdigit())
    by_phone = bool(digits) and len(digits) >= 3 and len(digits) >= len(q.replace(" ", "").replace("+", "")) - 1
    with db() as c:
        bot = [dict(r) for r in c.execute("SELECT * FROM clients ORDER BY created_at DESC")]
        store = {r["id"]: dict(r) for r in c.execute("SELECT * FROM billz_clients WHERE id IN "
                 "(SELECT billz_id FROM clients WHERE billz_id IS NOT NULL)")}
        tails = {(x["phone"] or "")[-9:] for x in bot if x.get("phone")}
        for r in c.execute("SELECT * FROM billz_clients WHERE phone_tail IN (%s)" % ",".join("?" * len(tails)), list(tails)):
            store.setdefault("tail:" + r["phone_tail"], dict(r))
        linked = [x["billz_id"] for x in bot if x.get("billz_id")]
        # остальные из базы магазина — кого нет в боте
        cond, args = ["1=1"], []
        if linked:
            cond.append("id NOT IN (%s)" % ",".join("?" * len(linked)))
            args += linked
        if tails:
            cond.append("COALESCE(phone_tail,'') NOT IN (%s)" % ",".join("?" * len(tails)))
            args += list(tails)
        base_where, base_args = " AND ".join(cond), list(args)
        if by_phone:
            cond.append("phones LIKE ?")
            args.append(f"%{digits[-9:]}%")
        elif q:
            cond.append("LOWER(COALESCE(first_name,'') || ' ' || COALESCE(last_name,'')) LIKE ?")
            args.append(f"%{q.lower()}%")
        where = " AND ".join(cond)
        found = c.execute(f"SELECT COUNT(*) FROM billz_clients WHERE {where}", args).fetchone()[0]
        rest_all = c.execute(f"SELECT COUNT(*) FROM billz_clients WHERE {base_where}", base_args).fetchone()[0]
        rows = c.execute(f"SELECT * FROM billz_clients WHERE {where} ORDER BY COALESCE(last_tx,'') DESC, first_name "
                         f"LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
        stiers = {r["billz_id"]: r["tier"] for r in c.execute(
            "SELECT billz_id, tier FROM store_tiers WHERE billz_id IN (%s)" % ",".join("?" * len(rows)), [r["id"] for r in rows])}
    items = []
    if offset == 0:
        for x in bot:
            name = client_full_name(x)
            if by_phone and digits[-9:] not in "".join(ch for ch in (x.get("phone") or "") if ch.isdigit()):
                continue
            if q and not by_phone and q.lower() not in (f"{name} {x.get('username') or ''}").lower():
                continue
            b = store.get(x.get("billz_id")) or store.get("tail:" + (x.get("phone") or "")[-9:]) or {}
            items.append({"bot_id": x["user_id"], "name": name or "Без имени", "phone": x.get("phone") or "",
                          "birth": _bday(x.get("birth_date")) or _bday(b.get("birth_date")), "lang": x.get("lang") or "",
                          "since": parse(x["created_at"]).strftime("%d.%m.%Y"), "tier": tier_of(x),
                          "balance": x.get("billz_balance") if x.get("billz_balance") is not None else b.get("balance"),
                          "last_tx": b.get("last_tx") or "", "in_store": bool(b or x.get("billz_id")),
                          "imported": x.get("source") == "import" and not x.get("lang")})
    for r in rows:
        items.append({"name": " ".join(v for v in (r["first_name"], r["last_name"]) if v) or "Без имени",
                      "phone": r["phone"] or "", "birth": _bday(r["birth_date"]), "balance": r["balance"] or 0,
                      "last_tx": r["last_tx"] or "", "in_store": True, "store_id": r["id"],
                      "tier": stiers.get(r["id"]) if stiers.get(r["id"]) in CLIENT_TIERS else "bronza"})
    return {"items": items, "more": max(0, found - offset - len(rows)), "loaded_store": offset + len(rows),
            "total": len(bot) + rest_all, "in_bot": len(bot), "status": flag_json("billz_import") or {}}


def clients_list(limit: int = 200) -> list:
    with db() as c:
        rows = c.execute("SELECT * FROM clients ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [{"id": r["user_id"], "name": client_full_name(dict(r)), "username": r["username"] or "",
             "phone": r["phone"], "tier": tier_of(dict(r)), "lang": r["lang"] or "",
             "birth": datetime.strptime(r["birth_date"], "%Y-%m-%d").strftime("%d.%m.%Y") if r["birth_date"] else None,
             "since": parse(r["created_at"]).strftime("%d.%m.%Y")} for r in rows]
