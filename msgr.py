"""RADI Chat (приложение Telegram для рабочих аккаунтов) — серверная часть.

- Подключение телефона: руководитель в кабинете получает 6-значный код (10 минут), вводит его в RADI Chat →
  телефон получает свой токен (в базе хранится только SHA-256). Руководитель может отключить телефон.
- Настройки для приложений: разрешения (редактирование, звонки, контакты…), белый список контактов компании,
  постоянное подключение. Приложение забирает их при запуске и раз в несколько минут.
- 💎 Карточка клиента BILLZ по Telegram-ID клиента: привязка из RADI Chat / бот клиентов / номер телефона.
- Журнал нарушений (попытки удалить, отправить номер и т. п.).
Личные данные клиентов отдаются только подключённым телефонам и не уходят во внешние сервисы.
"""
import hashlib
import json
import secrets
import threading
import time
from datetime import timedelta

import config
import core

CODE_MINUTES = 10
PERMS = {  # ключ → подпись в кабинете (порядок = порядок в кабинете)
    "edit_messages": "✏️ Редактировать сообщения",
    "share_contacts": "📇 Отправлять номера, @юзернеймы и ссылки",
    "calls": "📞 Звонить",
    "secret_chats": "🔒 Секретные чаты",
    "create_groups": "👥 Создавать группы и каналы",
    "save_restricted": "📥 Сохранять/пересылать из закрытых каналов (где запрещено)",
    "stories": "📖 Смотреть сторис",
    "archive": "🗄 Папка «Архив»",
    "delete_chats": "🗑 Удалять чаты целиком",
    "archive_chats": "🗄 Убирать чаты в архив",
    "move_stage": "🔀 Переносить клиента с этапа на этап (и в другую воронку)",
    "switch_funnel": "🗂 Переключать воронку (вверху «Новые ▾»)",
    "settings": "⚙️ Вкладка «Настройки» (профиль, добавить аккаунт)",
}
ASSIGN_MODES = {
    "first": "Кто первым ответил — тот и ведёт",
    "round": "Раздаёт бот по очереди (кто на смене)",
    "manual": "Назначает руководитель",
}
PERMS_ON = {"move_stage", "switch_funnel"}        # эти по умолчанию разрешены
CONTACTS_MODES = {"mine": "Только назначенные ему", "none": "Никто", "all": "Все"}
TIMEOUT_ACTIONS = {"keep": "остаётся у менеджера", "queue": "уходит в общие «Новые»", "notify": "уведомление руководителю"}
FUNNELS = ["Новые", "Повторные", "Постоянные"]   # воронки — категории клиента (фиксированные)
FUNNEL_COUNT = len(FUNNELS)
STAGE_MAX = 10                                     # этапов в каждой воронке — до 10, задаёт руководитель
STAGES_DEFAULT = ["Новый"]                         # по умолчанию один этап
DEFAULTS = {"perms": {k: k in PERMS_ON for k in PERMS}, "whitelist": [], "keepalive": True,
            "assign_mode": "first", "unassigned_visible": True, "timeout_min": 0, "timeout_action": "keep",
            "contacts_mode": "mine"}


def init() -> None:
    with core.db() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS msgr_devices(
                token_hash TEXT PRIMARY KEY, name TEXT, created_at TEXT, created_by INTEGER,
                last_seen TEXT, app_version TEXT, disabled INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS msgr_codes(code TEXT PRIMARY KEY, name TEXT, created_by INTEGER, expires REAL);
            CREATE TABLE IF NOT EXISTS msgr_links(tg_id INTEGER PRIMARY KEY, billz_id TEXT, by_device TEXT, at TEXT);
            CREATE TABLE IF NOT EXISTS msgr_kv(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS msgr_hidden(peer INTEGER PRIMARY KEY, at TEXT);
            CREATE TABLE IF NOT EXISTS msgr_deleted(number_id INTEGER, peer INTEGER, at TEXT, PRIMARY KEY(number_id, peer));
            CREATE TABLE IF NOT EXISTS msgr_dialogs(number_id INTEGER, peer INTEGER, title TEXT, username TEXT, kind TEXT,
                last TEXT, PRIMARY KEY(number_id, peer));
            CREATE TABLE IF NOT EXISTS msgr_erp_links(tg_id INTEGER PRIMARY KEY, phone TEXT, by_device TEXT, at TEXT);
            CREATE TABLE IF NOT EXISTS msgr_peer_phones(tg_id INTEGER PRIMARY KEY, phone TEXT, at TEXT);
            CREATE TABLE IF NOT EXISTS msgr_assign(peer INTEGER PRIMARY KEY, staff_uid INTEGER, at TEXT, how TEXT);
            CREATE TABLE IF NOT EXISTS msgr_groups(peer INTEGER PRIMARY KEY, title TEXT, kind TEXT, seen TEXT);
            CREATE TABLE IF NOT EXISTS msgr_staff(staff_uid INTEGER PRIMARY KEY, perms TEXT, see_others INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS msgr_violations(
                id INTEGER PRIMARY KEY, device TEXT, kind TEXT, peer INTEGER, detail TEXT, at TEXT);
            CREATE TABLE IF NOT EXISTS msgr_logins(
                staff_uid INTEGER PRIMARY KEY, login TEXT UNIQUE, pass_hash TEXT, salt TEXT,
                number_id INTEGER, created_at TEXT, created_by INTEGER);
            CREATE TABLE IF NOT EXISTS msgr_chat_funnel(
                staff_uid INTEGER, peer INTEGER, idx INTEGER, stage INTEGER DEFAULT 1, at TEXT,
                PRIMARY KEY(staff_uid, peer));
            CREATE TABLE IF NOT EXISTS msgr_num_chat_funnel(
                number_id INTEGER, peer INTEGER, idx INTEGER, stage INTEGER DEFAULT 1, at TEXT,
                PRIMARY KEY(number_id, peer));
        """)
        for table, col in (("msgr_devices", "staff_uid"), ("msgr_codes", "staff_uid"),
                           ("msgr_staff", "funnels"), ("msgr_chat_funnel", "stage"), ("msgr_staff", "contacts_mode"),
                           ("msgr_groups", "number_id"), ("msgr_dialogs", "phone")):
            if col not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {'TEXT' if col in ('funnels', 'contacts_mode', 'phone') else 'INTEGER'}")


def staff() -> list:
    """Сотрудники и руководители — за кем можно закрепить телефон."""
    import config
    seen, out = set(), []
    for uid in list(getattr(config, "EMPLOYEES", [])) + list(getattr(config, "ADMINS", [])):
        if uid not in seen:
            seen.add(uid)
            out.append({"uid": uid, "name": core.name(uid)})
    return out


def _now() -> str:
    return core.now().strftime(core.FMT)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------- настройки ----------

def settings() -> dict:
    with core.db() as c:
        r = c.execute("SELECT value FROM msgr_kv WHERE key='settings'").fetchone()
    s = json.loads(r["value"]) if r else {}
    out = json.loads(json.dumps(DEFAULTS))
    out["perms"].update({k: bool(v) for k, v in (s.get("perms") or {}).items() if k in PERMS})
    out["whitelist"] = [str(x).strip() for x in (s.get("whitelist") or []) if str(x).strip()][:200]
    out["keepalive"] = bool(s.get("keepalive", True))
    out["assign_mode"] = s.get("assign_mode") if s.get("assign_mode") in ASSIGN_MODES else "first"
    out["unassigned_visible"] = bool(s.get("unassigned_visible", True))
    out["timeout_min"] = max(0, min(1440, int(s.get("timeout_min") or 0)))
    out["timeout_action"] = s.get("timeout_action") if s.get("timeout_action") in TIMEOUT_ACTIONS else "keep"
    out["contacts_mode"] = s.get("contacts_mode") if s.get("contacts_mode") in CONTACTS_MODES else "mine"
    return out


def save_settings(perms: dict = None, whitelist=None, keepalive=None, assign: dict = None) -> dict:
    s = settings()
    if perms is not None:
        s["perms"].update({k: bool(v) for k, v in perms.items() if k in PERMS})
    if whitelist is not None:
        if isinstance(whitelist, str):
            whitelist = whitelist.replace(",", "\n").splitlines()
        s["whitelist"] = [str(x).strip() for x in whitelist if str(x).strip()][:200]
    if keepalive is not None:
        s["keepalive"] = bool(keepalive)
    for k, v in (assign or {}).items():
        if k in ("assign_mode", "unassigned_visible", "timeout_min", "timeout_action", "contacts_mode"):
            s[k] = v
    with core.db() as c:
        c.execute("INSERT OR REPLACE INTO msgr_kv(key, value) VALUES('settings', ?)", (json.dumps(s, ensure_ascii=False),))
    return s


# ---------- подключение телефонов ----------

KEY_DIGITS = 8  # ключ — только цифры, удобно вводить на телефоне


def _norm_code(s) -> str:
    return "".join(ch for ch in str(s or "") if ch.isdigit())


def fmt_key(code: str) -> str:
    return f"{code[:4]}-{code[4:]}" if len(code) == 8 else code


def staff_number(staff_uid: int):
    """На каком рабочем номере сейчас работает сотрудник (по включённым телефонам)."""
    with core.db() as c:
        r = c.execute("SELECT number_id FROM msgr_devices WHERE staff_uid=? AND disabled=0 AND number_id IS NOT NULL "
                      "LIMIT 1", (staff_uid,)).fetchone()
    return r["number_id"] if r else None


def new_code(admin_uid: int, staff_uid: int = 0, name: str = "", number_id: int = 0) -> dict:
    """Ключ доступа для сотрудника staff_uid на рабочем номере number_id (8 символов, 10 минут, один раз).
    Воронки: один сотрудник может иметь ключи сразу на нескольких рабочих номерах (вторая/третья воронка)."""
    staff_uid, number_id = int(staff_uid or 0), int(number_id or 0)
    if staff_uid and staff_uid not in {x["uid"] for x in staff()}:
        staff_uid = 0
    name = core.name(staff_uid) if staff_uid else (name or "").strip()[:60]
    code = "".join(secrets.choice("0123456789") for _ in range(KEY_DIGITS))
    with core.db() as c:
        c.execute("DELETE FROM msgr_codes WHERE expires < ?", (time.time(),))
        c.execute("INSERT OR REPLACE INTO msgr_codes(code, name, created_by, expires, staff_uid, number_id) "
                  "VALUES(?, ?, ?, ?, ?, ?)",
                  (code, name, admin_uid, time.time() + CODE_MINUTES * 60, staff_uid or None, number_id or None))
    out = {"ok": True, "code": fmt_key(code), "minutes": CODE_MINUTES, "name": name, "can_send": bool(staff_uid)}
    return out


def send_key_to_staff(staff_uid: int, code: str, number_title: str = "") -> dict:
    """Отправить ключ сотруднику разовым сообщением в бот сотрудников."""
    staff_uid = int(staff_uid or 0)
    if not staff_uid:
        return {"ok": False, "error": "Не выбран сотрудник."}
    text = ("🔑 Ваш ключ для входа в RADI Chat:\n\n" + fmt_key(_norm_code(code)) +
            "\n\nДействует 10 минут, вводится один раз." +
            (f"\nРабочий номер: {number_title}" if number_title else "") +
            "\n\nRADI Chat kirish kaliti — 10 daqiqa, bir marta.")
    with core.db() as c:
        core.notify(c, staff_uid, text)
    return {"ok": True}


_pair_fails = {}
_all_fails = []


def _code_row(code: str, ip: str):
    """Строка ключа или (None, ошибка). Не больше 10 ошибок в час с адреса и 60 в час всего."""
    now = time.time()
    fails = [t for t in _pair_fails.get(ip, []) if now - t < 3600]
    _all_fails[:] = [t for t in _all_fails if now - t < 3600]
    if len(fails) >= 10 or len(_all_fails) >= 60:
        return None, "Слишком много попыток. Попробуйте через час."
    with core.db() as c:
        r = c.execute("SELECT * FROM msgr_codes WHERE code=? AND expires >= ?", (_norm_code(code), now)).fetchone()
    if not r:
        _pair_fails[ip] = fails + [now]
        _all_fails.append(now)
        return None, "Ключ неверный или устарел. Получите новый у руководителя."
    return dict(r), ""


def _make_device(staff_uid, number_id, created_by, device_name: str = "", auth_hash: str = None, name: str = None) -> dict:
    token = secrets.token_urlsafe(32)
    nm = (name or "").strip() or (device_name or "").strip()[:60] or "Телефон"
    with core.db() as c:
        c.execute("INSERT INTO msgr_devices(token_hash, name, created_at, created_by, last_seen, staff_uid, number_id, auth_hash) "
                  "VALUES(?, ?, ?, ?, ?, ?, ?, ?)", (_hash(token), nm, _now(), created_by, _now(),
                                                     staff_uid, number_id, auth_hash))
    return {"ok": True, "token": token, "name": nm}


def _new_device(r: dict, device_name: str, auth_hash: str = None) -> dict:
    with core.db() as c:
        c.execute("DELETE FROM msgr_codes WHERE code=?", (r["code"],))
    return _make_device(r["staff_uid"], r.get("number_id"), r["created_by"], device_name, auth_hash, name=r["name"])


def pair(code: str, device_name: str = "", ip: str = "") -> dict:
    """Ключ → токен телефона (телефон уже вошёл в рабочий аккаунт сам)."""
    r, err = _code_row(code, ip)
    return _new_device(r, device_name) if r else {"ok": False, "error": err}


def keylogin(code: str, login_token: str, device_name: str = "", ip: str = "") -> dict:
    """Вход телефона в рабочий аккаунт только по ключу: сервер подтверждает токен входа от имени рабочего номера."""
    r, err = _code_row(code, ip)
    if not r:
        return {"ok": False, "error": err}
    if not r.get("number_id"):
        return {"ok": False, "error": "Ключ выдан без рабочего номера. Получите новый ключ в кабинете."}
    import tgnumbers
    acc = tgnumbers.accept_login_token(r["number_id"], login_token)
    if not acc.get("ok"):
        return acc
    out = _new_device(r, device_name, acc["auth_hash"])
    out["number_id"] = r["number_id"]
    out["funnel"] = dev_funnel({"number_id": r["number_id"]})
    out["name"] = core.name(r["staff_uid"]) if r["staff_uid"] else (r["name"] or "")
    return out


# ---------- вход менеджера по логину/паролю + воронки ----------

def _pwhash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", (password or "").encode(), bytes.fromhex(salt), 120_000).hex()


def set_login(admin_uid: int, staff_uid: int, number_id: int, login: str, password: str = "") -> dict:
    """Руководитель задаёт менеджеру логин/пароль для входа в приложение (один логин на сотрудника)."""
    login = (login or "").strip().lower()[:40]
    staff_uid, number_id = int(staff_uid or 0), int(number_id or 0)
    if not login:
        return {"ok": False, "error": "Введите логин."}
    if not login.replace("_", "").isalnum() or not login.isascii():
        return {"ok": False, "error": "Логин — латиница, цифры и _ (без пробелов)."}
    if staff_uid not in {x["uid"] for x in staff()}:
        return {"ok": False, "error": "Выберите сотрудника."}
    if not number_id:
        return {"ok": False, "error": "Выберите рабочий номер."}
    with core.db() as c:
        taken = c.execute("SELECT staff_uid FROM msgr_logins WHERE login=?", (login,)).fetchone()
        if taken and taken["staff_uid"] != staff_uid:
            return {"ok": False, "error": "Такой логин уже занят другим сотрудником."}
        old = c.execute("SELECT pass_hash, salt FROM msgr_logins WHERE staff_uid=?", (staff_uid,)).fetchone()
        if password:
            salt = secrets.token_hex(16)
            ph = _pwhash(password, salt)
        elif old:  # меняем только логин/номер, пароль оставляем прежний
            salt, ph = old["salt"], old["pass_hash"]
        else:
            return {"ok": False, "error": "Придумайте пароль."}
        c.execute("INSERT INTO msgr_logins(staff_uid, login, pass_hash, salt, number_id, created_at, created_by) "
                  "VALUES(?, ?, ?, ?, ?, ?, ?) ON CONFLICT(staff_uid) DO UPDATE SET "
                  "login=excluded.login, pass_hash=excluded.pass_hash, salt=excluded.salt, number_id=excluded.number_id",
                  (staff_uid, login, ph, salt, number_id, _now(), admin_uid))
    return {"ok": True}


def del_login(staff_uid: int) -> dict:
    with core.db() as c:
        c.execute("DELETE FROM msgr_logins WHERE staff_uid=?", (int(staff_uid or 0),))
    return {"ok": True}


def logins() -> list:
    import tgnumbers
    nums = {n["id"]: n["title"] for n in tgnumbers.numbers()}
    with core.db() as c:
        rows = c.execute("SELECT * FROM msgr_logins ORDER BY created_at DESC").fetchall()
    return [{"staff_uid": r["staff_uid"], "name": core.name(r["staff_uid"]), "login": r["login"],
             "number_id": r["number_id"], "number": nums.get(r["number_id"], "—")} for r in rows]


def mgr_login(login: str, password: str, login_token: str, device_name: str = "", ip: str = "") -> dict:
    """Вход менеджера по логину/паролю: сервер подтверждает вход в рабочий номер и выдаёт токен устройства."""
    login = (login or "").strip().lower()[:40]
    now = time.time()
    fails = [t for t in _pair_fails.get(ip, []) if now - t < 3600]
    _all_fails[:] = [t for t in _all_fails if now - t < 3600]
    if len(fails) >= 10 or len(_all_fails) >= 60:
        return {"ok": False, "error": "Слишком много попыток. Попробуйте через час."}
    with core.db() as c:
        r = c.execute("SELECT * FROM msgr_logins WHERE login=?", (login,)).fetchone()
    if not r or _pwhash(password or "", r["salt"]) != r["pass_hash"]:
        _pair_fails[ip] = fails + [now]
        _all_fails.append(now)
        return {"ok": False, "error": "Неверный логин или пароль."}
    if not r["number_id"]:
        return {"ok": False, "error": "Для этого логина не задан рабочий номер. Обратитесь к руководителю."}
    import tgnumbers
    acc = tgnumbers.accept_login_token(r["number_id"], login_token)
    if not acc.get("ok"):
        return acc
    out = _make_device(r["staff_uid"], r["number_id"], r["created_by"], device_name,
                       acc["auth_hash"], name=core.name(r["staff_uid"]))
    out["number_id"] = r["number_id"]
    out["funnel"] = dev_funnel({"number_id": r["number_id"]})
    out["name"] = core.name(r["staff_uid"])
    import config
    out["owner"] = r["staff_uid"] in set(getattr(config, "ADMINS", []))
    return out


def funnels(nid=0) -> list:
    """Названия трёх воронок (категорий клиента). У номера — свои, если руководитель переименовал
    (кабинет → номер → Воронки и этапы → «✏️ Названия воронок»); иначе — стандартные."""
    names = _num_raw(nid).get("funnels") if nid else None
    if isinstance(names, list) and len(names) == FUNNEL_COUNT:
        return [str(x).strip()[:20] or FUNNELS[i] for i, x in enumerate(names)]
    return list(FUNNELS)


def set_num_funnels(nid: int, names) -> dict:
    nid = int(nid or 0)
    if not nid:
        return {"ok": False, "error": "Нет номера."}
    names = [str(x or "").strip()[:20] for x in (names or [])][:FUNNEL_COUNT]
    if len(names) != FUNNEL_COUNT or not all(names):
        return {"ok": False, "error": "Заполните названия всех трёх воронок."}
    if len({x.lower() for x in names}) != FUNNEL_COUNT:
        return {"ok": False, "error": "Названия воронок не должны повторяться."}
    d = _num_raw(nid)
    if names == FUNNELS:
        d.pop("funnels", None)
    else:
        d["funnels"] = names
    _num_write(nid, d)
    return {"ok": True, "funnels": funnels(nid)}


def _clamp_funnel(f) -> int:
    try:
        f = int(f or 1)
    except Exception:  # noqa: BLE001
        f = 1
    return max(1, min(FUNNEL_COUNT, f))


def stages_all() -> dict:
    """Этапы по воронкам: {"1": [...], "2": [...], "3": [...]}. До 10 на воронку, задаёт руководитель."""
    with core.db() as c:
        r = c.execute("SELECT value FROM msgr_kv WHERE key='funnel_stages'").fetchone()
    try:
        data = json.loads(r["value"]) if r and r["value"] else {}
    except Exception:  # noqa: BLE001
        data = {}
    if not isinstance(data, dict):
        data = {}
    out = {}
    for f in range(1, FUNNEL_COUNT + 1):
        names = data.get(str(f))
        clean = [str(n).strip()[:30] for n in names if str(n).strip()][:STAGE_MAX] if isinstance(names, list) else []
        out[str(f)] = clean or list(STAGES_DEFAULT)
    return out


def stages(funnel_idx: int) -> list:
    return stages_all().get(str(_clamp_funnel(funnel_idx)), list(STAGES_DEFAULT))


def set_stages(funnel_idx: int, names) -> dict:
    """Руководитель задаёт этапы одной воронки (1–10)."""
    f = _clamp_funnel(funnel_idx)
    clean = [str(n).strip()[:30] for n in (names or []) if str(n).strip()][:STAGE_MAX]
    if not clean:
        clean = list(STAGES_DEFAULT)
    data = stages_all()
    data[str(f)] = clean
    with core.db() as c:
        c.execute("INSERT INTO msgr_kv(key, value) VALUES('funnel_stages', ?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (json.dumps(data, ensure_ascii=False),))
    return {"ok": True, "funnel": f, "stages": clean}


# ---------- настройки рабочего номера (у каждого номера свои этапы и свой робот) ----------
# Пока у номера своего нет — берутся общие (так при переходе ничего не меняется).

NUM_ASSIGN_KEYS = ("assign_mode", "unassigned_visible", "timeout_min", "timeout_action")


def _num_raw(nid: int) -> dict:
    with core.db() as c:
        r = c.execute("SELECT value FROM msgr_kv WHERE key=?", (f"num:{int(nid or 0)}",)).fetchone()
    try:
        d = json.loads(r["value"]) if r and r["value"] else {}
    except Exception:  # noqa: BLE001
        d = {}
    return d if isinstance(d, dict) else {}


def _num_write(nid: int, d: dict) -> None:
    with core.db() as c:
        c.execute("INSERT INTO msgr_kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (f"num:{int(nid)}", json.dumps(d, ensure_ascii=False)))


def num_settings(nid) -> dict:
    """Этапы, робот и «нет ответа» номера nid (0 / None — общие)."""
    s = settings()
    out = {k: s[k] for k in NUM_ASSIGN_KEYS}
    out["stages"] = stages_all()
    out["robot"] = None  # None — раздавать всем менеджерам номера
    out["own"] = False
    if not nid:
        return out
    d = _num_raw(nid)
    if d:
        out["own"] = True
    if d.get("assign_mode") in ASSIGN_MODES:
        out["assign_mode"] = d["assign_mode"]
    if "unassigned_visible" in d:
        out["unassigned_visible"] = bool(d["unassigned_visible"])
    if "timeout_min" in d:
        out["timeout_min"] = max(0, min(1440, int(d.get("timeout_min") or 0)))
    if d.get("timeout_action") in TIMEOUT_ACTIONS:
        out["timeout_action"] = d["timeout_action"]
    if isinstance(d.get("stages"), dict):
        for f in range(1, FUNNEL_COUNT + 1):
            names = d["stages"].get(str(f))
            if isinstance(names, list):
                clean = [str(n).strip()[:30] for n in names if str(n).strip()][:STAGE_MAX]
                if clean:
                    out["stages"][str(f)] = clean
    if isinstance(d.get("robot"), list):
        out["robot"] = [int(x) for x in d["robot"] if str(x).lstrip("-").isdigit()]
    return out


def save_num_settings(nid: int, assign: dict = None, robot=None) -> dict:
    nid = int(nid or 0)
    if not nid:
        return {"ok": False, "error": "Нет номера."}
    d = _num_raw(nid)
    for k, v in (assign or {}).items():
        if k in NUM_ASSIGN_KEYS:
            d[k] = v
    if robot is not None:
        d["robot"] = [int(x) for x in robot if str(x).lstrip("-").isdigit()]
    _num_write(nid, d)
    return {"ok": True}


def set_num_stages(nid: int, funnel_idx: int, names) -> dict:
    nid = int(nid or 0)
    if not nid:
        return set_stages(funnel_idx, names)
    f = _clamp_funnel(funnel_idx)
    clean = [str(n).strip()[:30] for n in (names or []) if str(n).strip()][:STAGE_MAX] or list(STAGES_DEFAULT)
    d = _num_raw(nid)
    st = num_settings(nid)["stages"]
    st[str(f)] = clean
    d["stages"] = st
    _num_write(nid, d)
    return {"ok": True, "funnel": f, "stages": clean}


def copy_num_stages(from_nid: int, to_nid: int) -> dict:
    to_nid = int(to_nid or 0)
    if not to_nid:
        return {"ok": False, "error": "Нет номера."}
    d = _num_raw(to_nid)
    d["stages"] = num_settings(int(from_nid or 0))["stages"]
    src = _num_raw(int(from_nid or 0)).get("funnels")  # и названия воронок
    if src:
        d["funnels"] = src
    else:
        d.pop("funnels", None)
    _num_write(to_nid, d)
    return {"ok": True}


def number_of_tg(tg_user_id) -> int:
    """Рабочий номер по Telegram id аккаунта (0 — не подключён)."""
    if not tg_user_id:
        return 0
    with core.db() as c:
        r = c.execute("SELECT id FROM msgr_numbers WHERE tg_user_id=?", (int(tg_user_id),)).fetchone()
    return r["id"] if r else 0


def number_of_phone(phone) -> int:
    t = _tail(phone)
    if not t:
        return 0
    with core.db() as c:
        for r in c.execute("SELECT id, phone FROM msgr_numbers"):
            if _tail(r["phone"]) == t:
                return r["id"]
    return 0


def _conn_numbers() -> dict:
    """conn_id бизнес-подключения → id рабочего номера (по Telegram id аккаунта)."""
    with core.db() as c:
        try:
            rows = c.execute("SELECT b.id AS conn, n.id AS nid FROM biz_connections b "
                             "JOIN msgr_numbers n ON n.tg_user_id = b.user_id").fetchall()
        except Exception:  # noqa: BLE001
            return {}
    return {r["conn"]: r["nid"] for r in rows}


def num_managers(nid: int) -> list:
    """Менеджеры номера: с логином на этот номер или с телефоном, подключённым к нему."""
    nid = int(nid or 0)
    with core.db() as c:
        a = {r["staff_uid"] for r in c.execute("SELECT staff_uid FROM msgr_logins WHERE number_id=?", (nid,))}
        b = {r["staff_uid"] for r in c.execute("SELECT DISTINCT staff_uid FROM msgr_devices WHERE number_id=? AND disabled=0 "
                                                "AND staff_uid IS NOT NULL", (nid,))}
    return sorted(a | b, key=lambda u: core.name(u).lower())


def num_stats() -> dict:
    """Для списка номеров: сколько менеджеров и чатов у каждого."""
    with core.db() as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM msgr_numbers")]
    return {str(n): {"managers": len(num_managers(n)), "chats": len(number_peers(n)), "err": dialogs_error(n)} for n in ids}


def _num_chat_rows(nid) -> list:
    """Воронка / этап чатов, выставленные руководителем в кабинете для всего номера."""
    if not nid:
        return []
    with core.db() as c:
        return c.execute("SELECT peer, idx, stage FROM msgr_num_chat_funnel WHERE number_id=?", (int(nid),)).fetchall()


def chat_funnels(staff_uid: int, nid=0) -> dict:
    """peer → воронка у менеджера: что выставил руководитель для номера, поверх — что менеджер переносил сам."""
    out = {str(r["peer"]): int(r["idx"] or 1) for r in _num_chat_rows(nid)}
    with core.db() as c:
        rows = c.execute("SELECT peer, idx FROM msgr_chat_funnel WHERE staff_uid=?", (int(staff_uid or 0),)).fetchall()
    out.update({str(r["peer"]): int(r["idx"] or 1) for r in rows})
    return out


def chat_stages(staff_uid: int, nid=0) -> dict:
    out = {str(r["peer"]): int(r["stage"] or 1) for r in _num_chat_rows(nid)}
    with core.db() as c:
        rows = c.execute("SELECT peer, stage FROM msgr_chat_funnel WHERE staff_uid=?", (int(staff_uid or 0),)).fetchall()
    out.update({str(r["peer"]): int(r["stage"] or 1) for r in rows})
    return out


def _set_chat(me: int, peer: int, funnel: int, stage: int) -> None:
    funnel = _clamp_funnel(funnel)
    stage = max(1, min(STAGE_MAX, int(stage or 1)))
    with core.db() as c:  # строка хранится и для 1 / 1 — иначе сработала бы воронка, выставленная руководителем
        c.execute("INSERT OR REPLACE INTO msgr_chat_funnel(staff_uid, peer, idx, stage, at) VALUES(?, ?, ?, ?, ?)",
                  (me, peer, funnel, stage, _now()))


def set_num_chat_funnel(nid: int, peers, funnel: int, stage: int = 1) -> int:
    """Руководитель (кабинет → номер → Чаты) ставит чаты в воронку / этап — у всех менеджеров этого номера.
    Личные переносы менеджеров для этих чатов сбрасываются, чтобы сразу было видно выбранное."""
    nid = int(nid or 0)
    if not nid:
        return 0
    funnel = _clamp_funnel(funnel)
    stage = max(1, min(STAGE_MAX, int(stage or 1)))
    mgrs = num_managers(nid)
    n = 0
    with core.db() as c:
        for p in (peers or [])[:20000]:
            try:
                p = int(p)
            except (TypeError, ValueError):
                continue
            if not p:
                continue
            if funnel <= 1 and stage <= 1:
                c.execute("DELETE FROM msgr_num_chat_funnel WHERE number_id=? AND peer=?", (nid, p))
            else:
                c.execute("INSERT OR REPLACE INTO msgr_num_chat_funnel(number_id, peer, idx, stage, at) VALUES(?, ?, ?, ?, ?)",
                          (nid, p, funnel, stage, _now()))
            if mgrs:
                c.execute(f"DELETE FROM msgr_chat_funnel WHERE peer=? AND staff_uid IN ({','.join('?' * len(mgrs))})",
                          (p, *mgrs))
            n += 1
    return n


def num_chat_funnels(nid) -> dict:
    """Для кабинета: peer → [воронка, этап], выставленные руководителем для номера."""
    return {r["peer"]: [int(r["idx"] or 1), int(r["stage"] or 1)] for r in _num_chat_rows(nid)}


def set_chat_funnel(dev: dict, peer: int, funnel: int) -> dict:
    """Менеджер перемещает клиента в воронку 1/2/3 (этап сбрасывается на первый)."""
    me = (dev or {}).get("staff_uid") or 0
    if not me:
        return {"ok": False, "error": "Нет сотрудника."}
    if not staff_perms(me)["perms"].get("move_stage"):
        return {"ok": False, "error": "Переносить клиентов запрещено руководителем."}
    peer = int(peer or 0)
    _set_chat(me, peer, funnel, 1)
    return {"ok": True, "funnel": _clamp_funnel(funnel)}


def set_chat_stage(dev: dict, peer: int, stage: int) -> dict:
    """Менеджер перемещает клиента на этап внутри его текущей воронки."""
    me = (dev or {}).get("staff_uid") or 0
    if not me:
        return {"ok": False, "error": "Нет сотрудника."}
    if not staff_perms(me)["perms"].get("move_stage"):
        return {"ok": False, "error": "Переносить клиентов запрещено руководителем."}
    peer = int(peer or 0)
    cur = chat_funnels(me, (dev or {}).get("number_id")).get(str(peer), 1)
    _set_chat(me, peer, cur, stage)
    return {"ok": True, "stage": max(1, min(STAGE_MAX, int(stage or 1)))}


def device(token: str, version: str = ""):
    """Подключённый и не отключённый телефон по токену (и отметка «был онлайн»)."""
    if not token:
        return None
    h = _hash(token)
    with core.db() as c:
        r = c.execute("SELECT * FROM msgr_devices WHERE token_hash=?", (h,)).fetchone()
        if not r or r["disabled"]:
            return None
        c.execute("UPDATE msgr_devices SET last_seen=?, app_version=COALESCE(NULLIF(?, ''), app_version) WHERE token_hash=?",
                  (_now(), version[:40], h))
    return dict(r)


def devices() -> list:
    with core.db() as c:
        rows = c.execute("SELECT * FROM msgr_devices ORDER BY disabled, created_at DESC").fetchall()
    return [{"id": r["token_hash"][:12], "name": core.name(r["staff_uid"]) if r["staff_uid"] else r["name"],
             "staff_uid": r["staff_uid"] or 0, "number_id": r["number_id"] if "number_id" in r.keys() else None,
             "since": (r["created_at"] or "")[:16],
             "seen": (r["last_seen"] or "")[:16], "version": r["app_version"] or "", "disabled": bool(r["disabled"])}
            for r in rows]


def owner_code_set() -> bool:
    with core.db() as c:
        r = c.execute("SELECT value FROM msgr_kv WHERE key='owner_code'").fetchone()
    return bool(r and r["value"])


def set_owner_code(code: str) -> None:
    """Код владельца для входа по номеру в приложении. Пустая строка — снять код (вход по номеру открыт)."""
    code = (code or "").strip()
    with core.db() as c:
        if code:
            c.execute("INSERT OR REPLACE INTO msgr_kv(key, value) VALUES('owner_code', ?)", (_hash(code),))
        else:
            c.execute("DELETE FROM msgr_kv WHERE key='owner_code'")


_gate_fails = []


def check_owner_code(code: str) -> dict:
    """Проверка кода владельца перед входом по номеру. Нет кода на сервере — вход по номеру открыт (первая настройка)."""
    now = time.time()
    _gate_fails[:] = [t for t in _gate_fails if now - t < 3600]
    if len(_gate_fails) >= 20:
        return {"ok": False, "error": "Слишком много попыток. Попробуйте позже."}
    with core.db() as c:
        r = c.execute("SELECT value FROM msgr_kv WHERE key='owner_code'").fetchone()
    if not (r and r["value"]):
        return {"ok": True, "open": True}  # код не задан — вход по номеру разрешён
    if _hash((code or "").strip()) == r["value"]:
        # Главный аккаунт (вход по номеру): пропуск в «Настройки → RADI Chat» приложения — только этот раздел кабинета.
        import appauth
        return {"ok": True, "owner_token": appauth.new_session(config.ADMINS[0], "radichat")}
    _gate_fails.append(now)
    return {"ok": False, "error": "Неверный код."}


def funnels_count() -> dict:
    """Сколько воронок (активных телефонов с рабочим номером) у каждого сотрудника."""
    with core.db() as c:
        rows = c.execute("SELECT staff_uid, COUNT(*) AS n FROM msgr_devices "
                         "WHERE disabled=0 AND staff_uid IS NOT NULL GROUP BY staff_uid").fetchall()
    return {r["staff_uid"]: r["n"] for r in rows}


def sessions_by_staff() -> list:
    """Активные сессии (включённые телефоны), сгруппированные по менеджеру. У каждого — его воронки (номер + ключ)."""
    import tgnumbers
    nums = {n["id"]: n["title"] for n in tgnumbers.numbers()}
    with core.db() as c:
        rows = c.execute("SELECT * FROM msgr_devices WHERE disabled=0 ORDER BY last_seen DESC").fetchall()
    by = {}
    for r in rows:
        uid = r["staff_uid"] or 0
        g = by.setdefault(uid, {"staff_uid": uid, "name": core.name(uid) if uid else (r["name"] or "Без имени"), "funnels": []})
        nid = r["number_id"] if "number_id" in r.keys() else None
        g["funnels"].append({"id": r["token_hash"][:12], "number_id": nid, "number": nums.get(nid, "— без номера —"),
                             "seen": (r["last_seen"] or "")[:16], "version": r["app_version"] or "",
                             "key_login": bool(r["auth_hash"] if "auth_hash" in r.keys() else None)})
    out = list(by.values())
    out.sort(key=lambda g: g["name"].lower())
    for g in out:
        g["count"] = len(g["funnels"])
    return out


def set_disabled(dev_id: str, disabled: bool) -> bool:
    """Отключить телефон: RADI перестаёт работать, а если вход был по ключу — завершается и сеанс Telegram."""
    dev_id = "".join(ch for ch in str(dev_id) if ch in "0123456789abcdef")[:12]
    if len(dev_id) < 12:
        return False
    with core.db() as c:
        r = c.execute("SELECT number_id, auth_hash FROM msgr_devices WHERE substr(token_hash, 1, 12)=?", (dev_id,)).fetchone()
        ok = c.execute("UPDATE msgr_devices SET disabled=? WHERE substr(token_hash, 1, 12)=?",
                       (1 if disabled else 0, dev_id)).rowcount > 0
    if ok and disabled and r and r["number_id"] and r["auth_hash"]:
        import tgnumbers
        if tgnumbers.reset_authorization(r["number_id"], r["auth_hash"]):
            with core.db() as c:  # сеанс Telegram завершён — включить обратно можно только новым ключом
                c.execute("UPDATE msgr_devices SET auth_hash=NULL WHERE substr(token_hash, 1, 12)=?", (dev_id,))
    return ok


# ---------- 💎 карточка клиента ----------

def _tail(phone) -> str:
    d = "".join(ch for ch in str(phone or "") if ch.isdigit())
    return d[-9:] if len(d) >= 9 else ""


def _find_billz_id(tg_id: int, phone: str = ""):
    """(billz_id, источник) — привязка RADI Chat → бот клиентов → номер телефона."""
    with core.db() as c:
        r = c.execute("SELECT billz_id FROM msgr_links WHERE tg_id=?", (tg_id,)).fetchone()
        if r and r["billz_id"]:
            return r["billz_id"], "link"
        bot = c.execute("SELECT billz_id, phone FROM clients WHERE user_id=?", (tg_id,)).fetchone()
        if bot and bot["billz_id"]:
            return bot["billz_id"], "bot"
        for p in (phone, bot["phone"] if bot else ""):
            t = _tail(p)
            if t:
                r = c.execute("SELECT id FROM billz_clients WHERE phone_tail=? OR phones LIKE ? LIMIT 1",
                              (t, f"%{t}%")).fetchone()
                if r:
                    return r["id"], "phone"
    return None, None


def card(tg_id: int, phone: str = "") -> dict:
    bid, src = _find_billz_id(tg_id, phone)
    notes = []
    with core.db() as c:
        for r in c.execute("SELECT uid, text, at FROM crm_notes WHERE chat_id=? ORDER BY id DESC LIMIT 20", (tg_id,)):
            notes.append({"text": r["text"], "who": core.name(r["uid"]), "at": (r["at"] or "")[:16]})
        bot = c.execute("SELECT * FROM clients WHERE user_id=?", (tg_id,)).fetchone()
        local = c.execute("SELECT * FROM billz_clients WHERE id=?", (bid,)).fetchone() if bid else None
        stier = c.execute("SELECT tier FROM store_tiers WHERE billz_id=?", (bid,)).fetchone() if bid else None
    if not bid:
        return {"found": False, "notes": notes, "in_bot": bool(bot)}
    tier = core.tier_of(dict(bot)) if bot else (stier["tier"] if stier and stier["tier"] in core.CLIENT_TIERS else "bronza")
    out = {"found": True, "source": src, "billz_id": bid, "tier": tier, "tier_title": core.tier_title(tier),
           "notes": notes, "in_bot": bool(bot)}
    if local:
        out.update({"name": " ".join(v for v in (local["first_name"], local["last_name"]) if v) or "Без имени",
                    "phone": local["phone"] or "", "balance": local["balance"] or 0, "last_tx": (local["last_tx"] or "")[:10]})
    try:  # свежие цифры из BILLZ (если недоступен — остаётся локальная копия)
        import erp
        if erp.enabled():
            b = erp.customer_card(bid)
            name = " ".join(v for v in (b.get("first_name"), b.get("last_name")) if v)
            out.update({k: v for k, v in {
                "name": name or out.get("name"),
                "phone": (b.get("phone_numbers") or [out.get("phone")])[0],
                "balance": b.get("balance"), "purchases": b.get("purchase_amount"), "debt": b.get("debt_amount"),
                "visits": b.get("visits_count"), "avg": b.get("average_purchase_amount"),
                "first_tx": str(b.get("first_purchase_date") or "")[:10], "last_tx": str(b.get("last_purchase_date") or "")[:10],
                "shop": b.get("registered_shop_name"), "billz_notes": (b.get("notes") or [])[:10],
            }.items() if v not in (None, "")})
    except Exception as e:  # noqa: BLE001
        out["billz_error"] = str(e)[:200]
    return out


def search(q: str) -> list:
    res = core.billz_base(q, 0, 20)
    items = []
    for x in res.get("items", []):
        bid = x.get("store_id")
        if not bid and x.get("bot_id"):
            with core.db() as c:
                r = c.execute("SELECT billz_id FROM clients WHERE user_id=?", (x["bot_id"],)).fetchone()
            bid = r["billz_id"] if r else None
        if bid:
            items.append({"billz_id": bid, "name": x.get("name") or "Без имени", "phone": x.get("phone") or "",
                          "last_tx": (x.get("last_tx") or "")[:10]})
    return items[:20]


def link(tg_id: int, billz_id: str, dev: dict) -> None:
    with core.db() as c:
        if billz_id:
            c.execute("INSERT OR REPLACE INTO msgr_links(tg_id, billz_id, by_device, at) VALUES(?, ?, ?, ?)",
                      (tg_id, billz_id, dev_name(dev), _now()))
        else:
            c.execute("DELETE FROM msgr_links WHERE tg_id=?", (tg_id,))


# ---------- 💎 карточка клиента RADI ERP (приложение RADI Chat на iPhone) ----------

def _erp_phone(tg_id: int, phone: str = "") -> str:
    """Номер клиента для RADI ERP: ручная привязка → номер из Telegram → номер из бота XUPING Bonus."""
    with core.db() as c:
        r = c.execute("SELECT phone FROM msgr_erp_links WHERE tg_id=?", (int(tg_id or 0),)).fetchone()
        if r and r["phone"]:
            return r["phone"]
        if len(_tail(phone)) == 9:
            return phone
        bot = c.execute("SELECT phone FROM clients WHERE user_id=?", (int(tg_id or 0),)).fetchone()
    return (bot["phone"] if bot and bot["phone"] else "") or ""


def erp_card(tg_id: int, phone: str = "") -> dict:
    """Карточка клиента из RADI ERP: по каждой компании, где он есть, — баллы, замороженные бонусы, долг, покупки."""
    import shop
    notes = []
    with core.db() as c:
        for r in c.execute("SELECT uid, text, at FROM crm_notes WHERE chat_id=? ORDER BY id DESC LIMIT 20", (int(tg_id or 0),)):
            notes.append({"text": r["text"], "who": core.name(r["uid"]), "at": (r["at"] or "")[:16]})
    ph = _erp_phone(tg_id, phone)
    tail = _tail(ph)
    row = None
    if tail:
        with core.db() as c:
            row = c.execute("SELECT * FROM shop_clients WHERE phone LIKE ? OR phone2 LIKE ? LIMIT 1",
                            ("%" + tail, "%" + tail)).fetchone()
    if not row:
        return {"found": False, "notes": notes, "phone": ph}
    with core.db() as c:
        cos = [r[0] for r in c.execute("SELECT company_id FROM shop_client_co WHERE client_id=? ORDER BY company_id", (row["id"],))]
        titles = {r["id"]: r["title"] for r in c.execute("SELECT id, title FROM shop_companies")}
    parts = []
    for co in cos or [1]:
        with shop.company_ctx(co):
            f = shop.find_client(row["phone"])
            with core.db() as c:
                s = c.execute("SELECT COUNT(*), COALESCE(SUM(amount - COALESCE(discount, 0)), 0), MIN(created_at), MAX(created_at) "
                              "FROM shop_sales WHERE client_id=? AND company_id=? AND status='ok'", (row["id"], co)).fetchone()
        debt = f.get("debt") or {}
        ln = f.get("last_note") or {}
        parts.append({"company": titles.get(co, ""), "tier": (f.get("tier_erp") or {}).get("title") or f.get("tier") or "",
                      "points": f.get("points") or 0, "frozen": f.get("frozen") or 0, "frozen_until": f.get("frozen_until") or "",
                      "debt": debt.get("left") or 0, "debt_due": debt.get("due") or "", "overdue_days": debt.get("overdue_days") or 0,
                      "visits": s[0] or 0, "purchases": round(s[1] or 0, 2),
                      "first_tx": (s[2] or "")[:10], "last_tx": (s[3] or "")[:10],
                      "last_note": (ln.get("text") or "") + (f" · {ln.get('by')}" if ln.get("by") else "")})
    return {"found": True, "client_id": row["id"], "name": row["name"] or "Без имени", "phone": shop._phone(row["phone"]),
            "birth": row["birth"] or "", "note": row["note"] or "", "companies": parts, "notes": notes}


def erp_search(q: str) -> list:
    import shop
    return [{"phone": x["phone"], "name": x.get("name") or "Без имени", "points": x.get("points") or 0,
             "erp": "erp" in (x.get("src") or [])} for x in shop.search_clients(q, 20)]


def erp_link(tg_id: int, phone: str, dev: dict) -> None:
    with core.db() as c:
        if len(_tail(phone)) == 9:
            c.execute("INSERT OR REPLACE INTO msgr_erp_links(tg_id, phone, by_device, at) VALUES(?, ?, ?, ?)",
                      (int(tg_id), str(phone)[:30], dev_name(dev), _now()))
        else:
            c.execute("DELETE FROM msgr_erp_links WHERE tg_id=?", (int(tg_id),))


# ---------- статус клиента из RADI ERP (плашка рядом с именем в приложении) ----------

_tiers_cache = {"at": 0.0, "map": {}}
TIERS_TTL = 120  # сек.: приложение спрашивает раз в минуту, база считается не чаще


def _peer_phones(c) -> dict:
    """Telegram id клиента → номер: бот XUPING Bonus → чаты рабочих номеров → номера из приложения → ручная привязка 💎."""
    out = {}
    for r in c.execute("SELECT user_id, phone FROM clients WHERE phone IS NOT NULL AND phone<>''"):
        out[int(r["user_id"])] = r["phone"]
    for r in c.execute("SELECT peer, phone FROM msgr_dialogs WHERE peer>0 AND phone IS NOT NULL AND phone<>''"):
        out[int(r["peer"])] = r["phone"]
    for r in c.execute("SELECT tg_id, phone FROM msgr_peer_phones"):
        out[int(r["tg_id"])] = r["phone"]
    for r in c.execute("SELECT tg_id, phone FROM msgr_erp_links"):
        if r["phone"]:
            out[int(r["tg_id"])] = r["phone"]
    return out


def client_tiers(force: bool = False) -> dict:
    """{"<tg id>": "bronza" | "plus" | "silver" | "gold"} — только клиенты, которые есть в RADI ERP (XUPING)."""
    if not force and time.time() - _tiers_cache["at"] < TIERS_TTL:
        return _tiers_cache["map"]
    import erp_clients
    out = {}
    try:
        with core.db() as c:
            phones = _peer_phones(c)
            bot, store = erp_clients._tier_maps(c)
            try:
                xp = {r[0] for r in c.execute("SELECT client_id FROM shop_client_co WHERE company_id=1")}
            except Exception:  # noqa: BLE001 — старая база без компаний
                xp = None
            by_tail = {}
            for r in c.execute("SELECT * FROM shop_clients"):
                if xp is not None and xp and r["id"] not in xp:
                    continue
                tier = erp_clients._tier_of(r, bot, store) or "bronza"
                for ph in (r["phone"], r["phone2"] if "phone2" in r.keys() else None):
                    t = _tail(ph)
                    if t:
                        by_tail[t] = tier
        for tg, ph in phones.items():
            t = _tail(ph)
            if t in by_tail:
                out[str(tg)] = by_tail[t]
    except Exception as e:  # noqa: BLE001 — статус не главное: без него приложение работает как раньше
        print("msgr.client_tiers", repr(e), flush=True)
        return _tiers_cache["map"]
    _tiers_cache.update(at=time.time(), map=out)
    return out


def note_phones(items) -> int:
    """Приложение присылает номера клиентов, которые видит (Telegram показывает номер, если клиент им делится)."""
    rows = []
    for x in (items or [])[:2000]:
        try:
            tg, ph = int(x.get("tg_id") or 0), str(x.get("phone") or "")
        except (TypeError, ValueError, AttributeError):
            continue
        if tg > 0 and len(_tail(ph)) == 9:
            rows.append((tg, ph[:30], _now()))
    if rows:
        with core.db() as c:
            before = {r[0]: r[1] for r in c.execute(
                "SELECT tg_id, phone FROM msgr_peer_phones WHERE tg_id IN (%s)" % ",".join("?" * len(rows)), [r[0] for r in rows])}
            new = [r for r in rows if _tail(before.get(r[0])) != _tail(r[1])]
            if new:
                c.executemany("INSERT OR REPLACE INTO msgr_peer_phones(tg_id, phone, at) VALUES(?, ?, ?)", new)
                _tiers_cache["at"] = 0.0  # новые номера — пересчитать при следующем запросе
            return len(new)
    return 0


# ---------- журнал нарушений ----------

def dev_funnel(dev: dict) -> str:
    """Название воронки (рабочего номера) телефона — для профиля в приложении."""
    nid = (dev or {}).get("number_id")
    if not nid:
        return ""
    import tgnumbers
    for n in tgnumbers.numbers():
        if n["id"] == nid:
            return n["title"]
    return ""


def dev_name(dev: dict) -> str:
    dev = dev or {}
    return core.name(dev["staff_uid"]) if dev.get("staff_uid") else dev.get("name", "")


def violation(dev: dict, kind: str, peer: int = 0, detail: str = "") -> None:
    with core.db() as c:
        c.execute("INSERT INTO msgr_violations(device, kind, peer, detail, at) VALUES(?, ?, ?, ?, ?)",
                  (dev_name(dev), str(kind)[:40], int(peer or 0), str(detail)[:300], _now()))
        c.execute("DELETE FROM msgr_violations WHERE at < ?",
                  ((core.now() - timedelta(days=90)).strftime(core.FMT),))


def violations(limit: int = 100) -> list:
    with core.db() as c:
        rows = c.execute("SELECT * FROM msgr_violations ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        names = {r["chat_id"]: r["chat_name"] for r in c.execute(
            "SELECT chat_id, chat_name FROM biz_messages WHERE chat_id IN (%s) GROUP BY chat_id" %
            ",".join("?" * len(rows)), [r["peer"] for r in rows])} if rows else {}
    return [{"device": r["device"], "kind": r["kind"], "peer": names.get(r["peer"]) or (str(r["peer"]) if r["peer"] else ""),
             "detail": r["detail"], "at": (r["at"] or "")[:16]} for r in rows]


# ---------- удалённое, пока телефон был офлайн (копия от бизнес-бота) ----------

def deleted(chat_id: int, limit: int = 100) -> list:
    with core.db() as c:
        rows = c.execute("SELECT msg_id, outgoing, kind, text, sent_at, deleted_at FROM biz_messages "
                         "WHERE chat_id=? AND deleted_at IS NOT NULL ORDER BY msg_id DESC LIMIT ?", (chat_id, limit)).fetchall()
    return [{"id": r["msg_id"], "out": bool(r["outgoing"]), "kind": r["kind"] or "text", "text": r["text"] or "",
             "sent": (r["sent_at"] or "")[:16], "deleted": (r["deleted_at"] or "")[:16]} for r in rows]


# ---------- назначение чатов сотрудникам ----------
# peer: id чата в Telegram (личный чат — id человека > 0; группа/канал — отрицательный, как в Telegram Bot API).
# Личные чаты без назначения видны всем (если unassigned_visible) — это очередь «Новые».
# Группы и каналы — только назначенным.

def staff_perms(staff_uid: int) -> dict:
    """Доступы сотрудника: свои (если заданы) поверх общих «по умолчанию»; see_others: 0 — не видит чужие,
    1 — только чтение, 2 — «новый менеджер»: видит все чаты своего номера (старые и новые) и пишет во все."""
    s = settings()
    base = s["perms"]
    with core.db() as c:
        r = c.execute("SELECT * FROM msgr_staff WHERE staff_uid=?", (staff_uid or 0,)).fetchone()
    own = json.loads(r["perms"]) if r and r["perms"] else None
    out = dict(base)
    if own is not None:
        out.update({k: bool(v) for k, v in own.items() if k in PERMS})
    own_contacts = r["contacts_mode"] if r and r["contacts_mode"] in CONTACTS_MODES else ""
    return {"perms": out, "custom": own is not None, "see_others": int(r["see_others"] or 0) if r else 0,
            "contacts_own": own_contacts, "contacts_mode": own_contacts or s["contacts_mode"]}


def save_staff(staff_uid: int, perms=None, see_others=None, reset: bool = False, contacts_mode=None) -> None:
    """contacts_mode: None — не менять, "" — как у всех, mine / none / all — свой выбор."""
    cur = staff_perms(staff_uid)
    contacts = "" if reset else (cur["contacts_own"] if contacts_mode is None
                                 else (contacts_mode if contacts_mode in CONTACTS_MODES else ""))
    own = None if reset else ({k: bool(v) for k, v in (perms or {}).items() if k in PERMS} if perms is not None
                              else (cur["perms"] if cur["custom"] else None))
    see = max(0, min(2, int(see_others))) if see_others is not None else cur["see_others"]
    with core.db() as c:
        c.execute("INSERT INTO msgr_staff(staff_uid, perms, see_others, contacts_mode) VALUES(?, ?, ?, ?) "
                  "ON CONFLICT(staff_uid) DO UPDATE SET perms=excluded.perms, see_others=excluded.see_others, "
                  "contacts_mode=excluded.contacts_mode",
                  (staff_uid, json.dumps(own) if own is not None else None, see, contacts or None))


def assign(peer: int, staff_uid: int, how: str = "admin") -> None:
    with core.db() as c:
        if staff_uid:
            c.execute("INSERT OR REPLACE INTO msgr_assign(peer, staff_uid, at, how) VALUES(?, ?, ?, ?)",
                      (int(peer), int(staff_uid), _now(), how))
        else:
            c.execute("DELETE FROM msgr_assign WHERE peer=?", (int(peer),))


def owner_of(peer: int):
    with core.db() as c:
        r = c.execute("SELECT staff_uid FROM msgr_assign WHERE peer=?", (int(peer),)).fetchone()
    return r["staff_uid"] if r else None


def claim(dev: dict, peer: int) -> dict:
    """Менеджер пишет клиенту: в режиме «кто первый» свободный чат закрепляется за ним."""
    me = (dev or {}).get("staff_uid") or 0
    who = owner_of(peer)
    if who == me and me:
        return {"ok": True, "mine": True}
    if me and staff_perms(me)["see_others"] == 2:  # «новый менеджер» — пишет во все чаты, ничего не закрепляя
        return {"ok": True, "mine": True}
    if who:
        return {"ok": False, "taken": True, "by": core.name(who)}
    if num_settings((dev or {}).get("number_id"))["assign_mode"] == "first" and me and peer > 0:
        assign(peer, me, "first")
        return {"ok": True, "mine": True, "claimed": True}
    return {"ok": False, "error": "Этот чат вам не назначен."}


def assignments_for(dev: dict) -> dict:
    """Для приложения: какие чаты мои, какие чужие и как вести себя со свободными."""
    me = (dev or {}).get("staff_uid") or 0
    s = num_settings((dev or {}).get("number_id"))  # этапы и правила рабочего номера этого телефона
    with core.db() as c:
        rows = c.execute("SELECT peer, staff_uid FROM msgr_assign").fetchall()
    sp = staff_perms(me)
    hidden = hidden_peers()
    mine = [r["peer"] for r in rows if r["staff_uid"] == me and r["peer"] not in hidden]
    others = [r["peer"] for r in rows if r["staff_uid"] != me and r["peer"] not in hidden]
    mode, unassigned, see, contacts = s["assign_mode"], s["unassigned_visible"], sp["see_others"], sp["contacts_mode"]
    if see == 2 and me:
        refresh_dialogs((dev or {}).get("number_id"), first_wait=True)
        # «Новый менеджер»: все чаты номера — его (и те, что были до него), писать можно везде; скрытые — не видны.
        # Для приложения это обычный режим «мои чаты», поэтому работает и в уже установленных версиях.
        own = set(number_peers((dev or {}).get("number_id")))
        mine = sorted((own | set(mine)) - hidden)
        others = [p for p in others if p not in own]  # чаты других рабочих номеров — не его
        mode, unassigned, see = "first", True, 0
        if contacts == "mine":
            contacts = "all"
    return {"enabled": bool(me), "mode": mode, "unassigned_visible": unassigned,
            "see_others": see, "all_chats": sp["see_others"] == 2,
            "contacts": contacts,                    # контакты и поиск: mine / none / all
            "mine": mine,
            "others": others + sorted(hidden),       # скрытые — как чужие (не видны), и отдельным списком
            "hidden": sorted(hidden),
            "funnels": funnels((dev or {}).get("number_id")),  # 3 воронки (названия — свои у номера)
            "stages": s["stages"],                  # этапы по воронкам: {"1":[...],"2":[...],"3":[...]}
            "chat_funnels": chat_funnels(me, (dev or {}).get("number_id")),  # peer -> номер воронки (1..3)
            "chat_stages": chat_stages(me, (dev or {}).get("number_id"))}         # peer -> номер этапа внутри воронки (1..10)


def hidden_peers() -> set:
    """Чаты, скрытые руководителем вручную (кабинет → номер → Чаты): их не видит ни один менеджер."""
    with core.db() as c:
        return {r["peer"] for r in c.execute("SELECT peer FROM msgr_hidden")}


def set_hidden(peers, on: bool) -> int:
    n = 0
    with core.db() as c:
        for p in (peers or [])[:20000]:
            try:
                p = int(p)
            except (TypeError, ValueError):
                continue
            if not p:
                continue
            if on:
                c.execute("INSERT OR REPLACE INTO msgr_hidden(peer, at) VALUES(?, ?)", (p, _now()))
            else:
                c.execute("DELETE FROM msgr_hidden WHERE peer=?", (p,))
            n += 1
    return n


def assign_many(peers, staff_uid: int) -> int:
    n = 0
    for p in (peers or [])[:20000]:
        try:
            p = int(p)
        except (TypeError, ValueError):
            continue
        if p:
            assign(p, staff_uid)
            n += 1
    return n


def _deleted(nid) -> dict:
    """Чаты, удалённые руководителем из номера (peer → когда). Чат возвращается, если после этого была переписка."""
    with core.db() as c:
        return {r["peer"]: r["at"] for r in c.execute("SELECT peer, at FROM msgr_deleted WHERE number_id=?", (int(nid or 0),))}


def number_peers(nid) -> list:
    """Все чаты рабочего номера: личные (с кем переписывался, по бизнес-боту) и его группы / каналы.
    Без номера — все чаты всех рабочих аккаунтов. Удалённые руководителем — без них (пока не было новой переписки)."""
    nid = int(nid or 0)
    with core.db() as c:
        if nid:
            conns = [k for k, v in _conn_numbers().items() if v == nid]
            ph = ",".join("?" * len(conns))
            rows = c.execute(f"SELECT chat_id AS p, MAX(sent_at) AS t FROM biz_messages WHERE conn_id IN ({ph}) GROUP BY chat_id",
                             conns).fetchall() if conns else []
            groups = c.execute("SELECT peer AS p, seen AS t FROM msgr_groups WHERE number_id=? UNION ALL "
                               "SELECT peer AS p, last AS t FROM msgr_dialogs WHERE number_id=? AND kind!='bot'", (nid, nid)).fetchall()
        else:
            rows = c.execute("SELECT DISTINCT chat_id AS p, '' AS t FROM biz_messages").fetchall()
            groups = c.execute("SELECT peer AS p, '' AS t FROM msgr_groups UNION SELECT peer AS p, '' AS t FROM msgr_dialogs WHERE kind!='bot'").fetchall()
    gone = _deleted(nid) if nid else {}
    alive = {}
    for r in list(rows) + list(groups):
        p = r["p"]
        if not p:
            continue
        if p in gone and (r["t"] or "") <= gone[p]:
            alive.setdefault(p, False)
        else:
            alive[p] = True
    return [p for p, ok in alive.items() if ok]


def delete_chats(nid: int, peers) -> int:
    """Руководитель удаляет чаты номера (кабинет → номер → Чаты → 🗑): сразу пропадают из кабинета и у менеджеров,
    в Telegram рабочего аккаунта удаляются в фоне. История в CRM / «Bot control» остаётся."""
    nid = int(nid or 0)
    ps = []
    for p in (peers or [])[:20000]:
        try:
            p = int(p)
        except (TypeError, ValueError):
            continue
        if p:
            ps.append(p)
    if not nid or not ps:
        return 0
    mgrs = num_managers(nid)
    now = _now()
    with core.db() as c:
        for p in ps:
            c.execute("INSERT OR REPLACE INTO msgr_deleted(number_id, peer, at) VALUES(?, ?, ?)", (nid, p, now))
            c.execute("DELETE FROM msgr_dialogs WHERE number_id=? AND peer=?", (nid, p))
            c.execute("DELETE FROM msgr_groups WHERE number_id=? AND peer=?", (nid, p))
            c.execute("DELETE FROM msgr_num_chat_funnel WHERE number_id=? AND peer=?", (nid, p))
            c.execute("DELETE FROM msgr_assign WHERE peer=?", (p,))
            c.execute("DELETE FROM msgr_hidden WHERE peer=?", (p,))
            if mgrs:
                c.execute(f"DELETE FROM msgr_chat_funnel WHERE peer=? AND staff_uid IN ({','.join('?' * len(mgrs))})", (p, *mgrs))

    def tg():
        import tgnumbers
        r = tgnumbers.delete_dialogs(nid, ps)
        _kv_set(f"delete_res:{nid}", json.dumps(dict(r, at=_now()), ensure_ascii=False)[:2000])
        print("msgr.delete_chats", nid, r, flush=True)
    threading.Thread(target=tg, daemon=True).start()
    return len(ps)


_dlg_busy = set()
DLG_QUICK_SEC, DLG_FULL_SEC, DLG_QUICK_N = 600, 3600, 300


def _kv_get(key):
    with core.db() as c:
        r = c.execute("SELECT value FROM msgr_kv WHERE key=?", (key,)).fetchone()
    return r["value"] if r else None


def _kv_set(key, value):
    with core.db() as c:
        c.execute("INSERT OR REPLACE INTO msgr_kv(key, value) VALUES(?, ?)", (key, str(value)))


def refresh_dialogs(nid, force: bool = False, wait: bool = False, first_wait: bool = False) -> None:
    """Список чатов рабочего аккаунта (с сервера, через сессию номера), в фоне, без ограничения по количеству:
    раз в час — полностью (все чаты, включая архив; ушедшие из аккаунта убираются),
    раз в 10 мин — быстро последние 300 (новые чаты и группы появляются сразу).
    force — «🔄 Обновить сейчас»: полная загрузка. Первый раз (ещё ничего нет) — быстрая с ожиданием, полная — в фоне.
    Ошибка запоминается (dialogs_err:<nid>) и видна в кабинете у номера."""
    nid = int(nid or 0)
    if not nid or nid in _dlg_busy:
        return
    now = time.time()
    full_at = float(_kv_get(f"dialogs_full:{nid}") or 0)
    quick_at = float(_kv_get(f"dialogs_at:{nid}") or 0)
    full = force or now - full_at >= DLG_FULL_SEC
    if not full and now - quick_at < DLG_QUICK_SEC:
        return
    first = not quick_at and not full_at
    # что загружать: «🔄» — всё; первый раз — сначала последние (быстро), потом всё; иначе — что пора
    modes = [True] if force else [False, True] if first else [True] if full else [False]
    now_n = bool(wait or (first_wait and first and not force))  # первый шаг — с ожиданием
    _dlg_busy.add(nid)

    def go(full_load: bool):
        import tgnumbers
        # отметки — до запроса: при ошибке не повторять на каждом открытии кабинета
        _kv_set(f"dialogs_at:{nid}", time.time())
        if full_load:
            _kv_set(f"dialogs_full:{nid}", time.time())
        try:
            items = tgnumbers.dialogs(nid, None if full_load else DLG_QUICK_N)
        except Exception as e:  # noqa: BLE001
            _kv_set(f"dialogs_err:{nid}", str(e)[:200] or type(e).__name__)
            print("msgr.refresh_dialogs", nid, repr(e), flush=True)
            return False
        _kv_set(f"dialogs_err:{nid}", "")
        rows = [(nid, d["peer"], d["title"][:120], d["username"][:64], d["kind"], d["last"], (d.get("phone") or "")[:30])
                for d in items]
        with core.db() as c:
            if full_load and items:  # полная загрузка — список целиком (ушедшие из аккаунта чаты убираются)
                c.execute("DELETE FROM msgr_dialogs WHERE number_id=?", (nid,))
            c.executemany("INSERT OR REPLACE INTO msgr_dialogs(number_id, peer, title, username, kind, last, phone) "
                          "VALUES(?, ?, ?, ?, ?, ?, ?)", rows)
        return True

    def run(steps):
        try:
            for m in steps:
                if not go(m):
                    break
        except Exception as e:  # noqa: BLE001
            print("msgr.refresh_dialogs", nid, repr(e), flush=True)
        finally:
            _dlg_busy.discard(nid)

    if not now_n:
        threading.Thread(target=run, args=(modes,), daemon=True).start()
    elif len(modes) == 1:
        run(modes)
    else:  # первый раз: дождаться быстрой загрузки, полную — в фоне
        try:
            ok = go(modes[0])
        except Exception as e:  # noqa: BLE001
            ok = False
            print("msgr.refresh_dialogs", nid, repr(e), flush=True)
        if ok:
            threading.Thread(target=run, args=(modes[1:],), daemon=True).start()
        else:
            _dlg_busy.discard(nid)


def dialogs_error(nid) -> str:
    """Почему сервер не может загрузить чаты номера (пусто — всё в порядке)."""
    return _kv_get(f"dialogs_err:{int(nid or 0)}") or ""


def num_sessions(nid: int) -> dict:
    """Все входы в рабочий аккаунт номера: сервер, телефоны менеджеров (RADI Chat), другие."""
    import tgnumbers
    try:
        items = tgnumbers.authorizations(int(nid))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"Telegram не ответил: {e}", "items": []}
    with core.db() as c:
        devs = {str(r["auth_hash"]): r["staff_uid"] for r in c.execute(
            "SELECT auth_hash, staff_uid FROM msgr_devices WHERE auth_hash IS NOT NULL AND number_id=?", (int(nid),))}
    day_ago = (core.now() - timedelta(days=1)).strftime(core.FMT)
    for a in items:
        uid = devs.get(a["hash"])
        if a["current"]:
            a["kind"] = "server"
        elif uid is not None or "radi" in (a["app"] or "").lower():
            a["kind"] = "manager"
            a["staff"] = core.name(uid) if uid else ""
        else:
            a["kind"] = "other"
        a["new"] = bool(a["created"] and a["created"] >= day_ago and not a["current"])
    order = {"server": 0, "manager": 1, "other": 2}
    items.sort(key=lambda a: a["active"] or "", reverse=True)  # свежие сверху
    items.sort(key=lambda a: order[a["kind"]])
    return {"ok": True, "items": items}


def kick_session(nid: int, auth_hash: str) -> bool:
    import tgnumbers
    ok = tgnumbers.reset_authorization(int(nid), str(auth_hash))
    if ok:
        with core.db() as c:
            c.execute("UPDATE msgr_devices SET auth_hash=NULL WHERE auth_hash=?", (str(auth_hash),))
    return ok


def kick_others(nid: int) -> int:
    """Завершить все «другие входы» (не сервер и не телефоны менеджеров в RADI Chat)."""
    r = num_sessions(nid)
    n = 0
    for a in r.get("items", []):
        if a["kind"] == "other" and kick_session(nid, a["hash"]):
            n += 1
    return n


def _on_shift(uid: int) -> bool:
    try:
        with core.db() as c:
            return c.execute("SELECT 1 FROM sessions WHERE user_id=? AND check_out IS NULL", (uid,)).fetchone() is not None
    except Exception:  # noqa: BLE001
        return True


def on_incoming(peer: int, owner_tg: int = 0) -> None:
    """Новое сообщение клиента (из бизнес-бота). Режим «по очереди»: свободный личный чат — следующему на смене
    среди менеджеров того рабочего номера, на который написал клиент (робот номера)."""
    nid = number_of_tg(owner_tg)
    s = num_settings(nid)
    if s["assign_mode"] != "round" or peer <= 0 or owner_of(peer):
        return
    with core.db() as c:
        if nid:
            devs = c.execute("SELECT DISTINCT staff_uid FROM msgr_devices WHERE disabled=0 AND staff_uid IS NOT NULL "
                             "AND number_id=?", (nid,)).fetchall()
        else:
            devs = c.execute("SELECT DISTINCT staff_uid FROM msgr_devices WHERE disabled=0 AND staff_uid IS NOT NULL").fetchall()
        cands = sorted(r["staff_uid"] for r in devs)
        if s["robot"] is not None:
            cands = [u for u in cands if u in s["robot"]]
        if not cands:
            return
        on = [u for u in cands if _on_shift(u)] or cands
        key = f"round_last:{nid}" if nid else "round_last"
        r = c.execute("SELECT value FROM msgr_kv WHERE key=?", (key,)).fetchone()
        last = int(r["value"]) if r else 0
        nxt = next((u for u in on if u > last), on[0])
        c.execute("INSERT OR REPLACE INTO msgr_kv(key, value) VALUES(?, ?)", (key, str(nxt)))
    assign(peer, nxt, "round")


def report_groups(items: list, number_id=None) -> None:
    """Приложение сообщает группы и каналы рабочего аккаунта (бизнес-бот видит только личные чаты)."""
    with core.db() as c:
        for it in (items or [])[:500]:
            try:
                peer = int(it.get("id"))
            except (TypeError, ValueError):
                continue
            if peer >= 0:
                continue
            c.execute("INSERT OR REPLACE INTO msgr_groups(peer, title, kind, seen, number_id) VALUES(?, ?, ?, ?, ?)",
                      (peer, str(it.get("title") or "")[:120], str(it.get("kind") or "group")[:10], _now(),
                       int(number_id) if number_id else None))


def chats_admin(q: str = "", limit: int = 100000, number_id: int = 0) -> list:
    """Для кабинета: последние чаты рабочих аккаунтов и кому назначены (number_id — только этого номера)."""
    q = (q or "").strip().lower()
    number_id = int(number_id or 0)
    conns = [k for k, v in _conn_numbers().items() if v == number_id] if number_id else None
    bots = set()  # чаты с ботами (вкладка «🤖 Боты»)
    with core.db() as c:
        if conns is None:
            rows = c.execute("SELECT chat_id, MAX(chat_name) AS name, MAX(chat_username) AS un, MAX(sent_at) AS last "
                             "FROM biz_messages GROUP BY chat_id ORDER BY last DESC LIMIT 500").fetchall()
            groups = c.execute("SELECT peer, title, kind, seen FROM msgr_groups ORDER BY title").fetchall()
        else:
            ph = ",".join("?" * len(conns)) or "''"
            rows = c.execute("SELECT chat_id, MAX(chat_name) AS name, MAX(chat_username) AS un, MAX(sent_at) AS last "
                             f"FROM biz_messages WHERE conn_id IN ({ph}) GROUP BY chat_id ORDER BY last DESC LIMIT 500",
                             conns).fetchall()
            groups = c.execute("SELECT peer, title, kind, seen FROM msgr_groups WHERE number_id=? ORDER BY title",
                               (number_id,)).fetchall()
            dlg = c.execute("SELECT peer, title, username, kind, last FROM msgr_dialogs WHERE number_id=?", (number_id,)).fetchall()
            known = {r["chat_id"] for r in rows} | {g["peer"] for g in groups}
            groups = list(groups) + [{"peer": d["peer"], "title": d["title"], "kind": d["kind"], "seen": d["last"]}
                                     for d in dlg if d["peer"] < 0 and d["peer"] not in known]
            extra = [{"chat_id": d["peer"], "name": d["title"], "un": d["username"], "last": d["last"], "kind": d["kind"]}
                     for d in dlg if d["peer"] > 0 and d["peer"] not in known]
            bots = {d["peer"] for d in dlg if d["kind"] == "bot"}
            rows = sorted(list(rows) + extra, key=lambda x: x["last"] or "", reverse=True)
        assigned = {r["peer"]: r["staff_uid"] for r in c.execute("SELECT peer, staff_uid FROM msgr_assign")}
    hidden = hidden_peers()
    nf = num_chat_funnels(number_id) if number_id else {}
    gone = _deleted(number_id) if number_id else {}
    if gone:  # удалённые руководителем — пока не было новой переписки
        groups = [g for g in groups if not (g["peer"] in gone and (g["seen"] or "") <= gone[g["peer"]])]
        rows = [r for r in rows if not (r["chat_id"] in gone and (r["last"] or "") <= gone[r["chat_id"]])]
    out = []
    groups = sorted(groups, key=lambda g: g["seen"] or "", reverse=True)  # новые группы — сверху
    for g in groups:  # группы и каналы — сверху: по умолчанию их не видит никто
        if q and q not in (g["title"] or "").lower():
            continue
        who = assigned.get(g["peer"])
        out.append({"peer": g["peer"], "name": ("📢 " if g["kind"] == "channel" else "👥 ") + (g["title"] or str(g["peer"])),
                    "username": "", "last": "", "staff_uid": who or 0, "staff": core.name(who) if who else "", "group": True,
                    "hidden": g["peer"] in hidden, "fs": nf.get(g["peer"], [1, 1]),
                    "kind": "channel" if g["kind"] == "channel" else "group"})
    for r in rows:
        name = r["name"] or str(r["chat_id"])
        if q and q not in f"{name} {r['un'] or ''}".lower():
            continue
        who = assigned.get(r["chat_id"])
        out.append({"peer": r["chat_id"], "name": name, "username": r["un"] or "", "last": (r["last"] or "")[:16],
                    "staff_uid": who or 0, "staff": core.name(who) if who else "", "hidden": r["chat_id"] in hidden,
                    "fs": nf.get(r["chat_id"], [1, 1]), "kind": "bot" if r["chat_id"] in bots else "user"})
        if len(out) >= limit:
            break
    return out


_last_timeout_check = 0.0


def check_timeouts() -> None:
    """Раз в минуту: клиент ждёт ответа дольше N минут → действие из настроек (в «Новые» или уведомление руководителю)."""
    global _last_timeout_check
    if time.time() - _last_timeout_check < 60:
        return
    _last_timeout_check = time.time()
    conns = _conn_numbers()
    cfg = {nid: num_settings(nid) for nid in set(conns.values())}
    cfg[0] = num_settings(0)
    active = [x for x in cfg.values() if x["timeout_min"] and x["timeout_action"] != "keep"]
    if not active:
        return
    limit = (core.now() - timedelta(minutes=min(x["timeout_min"] for x in active))).strftime(core.FMT)
    with core.db() as c:
        rows = c.execute("SELECT a.peer, a.staff_uid, m.chat_name, m.sent_at, m.conn_id FROM msgr_assign a "
                         "JOIN biz_messages m ON m.chat_id = a.peer "
                         "WHERE a.peer > 0 AND m.sent_at = (SELECT MAX(sent_at) FROM biz_messages WHERE chat_id = a.peer) "
                         "AND m.outgoing = 0 AND m.sent_at <= ? GROUP BY a.peer", (limit,)).fetchall()
        for r in rows:
            s = cfg.get(conns.get(r["conn_id"]), cfg[0])  # правила номера, на который писал клиент
            if not s["timeout_min"] or s["timeout_action"] == "keep":
                continue
            if r["sent_at"] > (core.now() - timedelta(minutes=s["timeout_min"])).strftime(core.FMT):
                continue
            key = f"timeout:{r['peer']}"
            done = c.execute("SELECT value FROM msgr_kv WHERE key=?", (key,)).fetchone()
            if done and done["value"] == r["sent_at"]:
                continue  # по этому сообщению клиента уже сработало
            c.execute("INSERT OR REPLACE INTO msgr_kv(key, value) VALUES(?, ?)", (key, r["sent_at"]))
            who = core.name(r["staff_uid"])
            if s["timeout_action"] == "queue":
                c.execute("DELETE FROM msgr_assign WHERE peer=?", (r["peer"],))
                text = f"⏱ RADI Chat: {who} не ответил(а) клиенту {r['chat_name']} {s['timeout_min']} мин — чат возвращён в «Новые»."
            else:
                text = f"⏱ RADI Chat: клиент {r['chat_name']} ждёт ответа больше {s['timeout_min']} мин. Менеджер: {who}."
            core.notify_admins(c, text)
